// Unit tests for exec.c/h: the output capture buffer and the taz_exec_start
// spawn engine.

#include <algorithm>
#include <chrono>
#include <csignal>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <cwchar>
#include <iostream>
#include <iterator>
#include <string>
#include <thread>
#include <vector>

#include <gtest/gtest.h>
#include <uv.h>

#ifdef _WIN32
#include <fcntl.h>
#include <io.h>
#include <windows.h>

// Needs <windows.h> first.
#include <versionhelpers.h>

#include "win32_token_test_support.h"
#endif

#include "helpers.h"
#include "taz/exec.h"
#ifdef _WIN32
#include "taz/win32_compat.h"
#endif

namespace
{

// Lets the env-merge tests below use this same binary as the spawned child:
// if TAZ_TEST_ECHO_ENV_VAR is set in the child's environment, print the
// value of the env var it names and exit immediately, before main()/gtest
// ever runs — static init order makes this safe regardless of what argv or
// gtest's own startup would otherwise do with a re-spawned test binary.
// On Windows, "*" prints every variable's name instead, one per line, in
// the order the child's environment block holds them.
struct EchoEnvOnStartup
{
    EchoEnvOnStartup() noexcept
    {
        const char *var_name = std::getenv("TAZ_TEST_ECHO_ENV_VAR");
        if (var_name == nullptr)
        {
            return;
        }
#ifdef _WIN32
        if (std::strcmp(var_name, "*") == 0)
        {
            PrintEnvNamesInBlockOrder();
            std::exit(0);
        }
#endif
        const char *value = std::getenv(var_name);
        (void)std::fputs(value != nullptr ? value : "", stdout);
        (void)std::fflush(stdout);
        std::exit(0);
    }

#ifdef _WIN32
    static void PrintEnvNamesInBlockOrder() noexcept
    {
        LPWCH block = GetEnvironmentStringsW();
        if (block == nullptr)
        {
            return;
        }
        for (const wchar_t *entry = block; *entry != L'\0';
             entry += std::wcslen(entry) + 1U)
        {
            // The hidden per-drive "=C:=C:\dir" entries start with '='.
            const wchar_t *eq =
                std::wcschr(entry + ((entry[0] == L'=') ? 1 : 0), L'=');
            const size_t len = (eq != nullptr) ? static_cast<size_t>(eq - entry)
                                               : std::wcslen(entry);
            char name[512];
            const int n = WideCharToMultiByte(
                CP_UTF8, 0, entry, static_cast<int>(len), name,
                static_cast<int>(sizeof(name)) - 1, nullptr, nullptr);
            if (n > 0)
            {
                name[n] = '\0';
                (void)std::printf("%s\n", name);
            }
        }
        (void)FreeEnvironmentStringsW(block);
        (void)std::fflush(stdout);
    }
#endif
};

const EchoEnvOnStartup echo_env_on_startup{};

void set_parent_env(const char *name, const char *value)
{
#ifdef _WIN32
    _putenv_s(name, value);
#else
    setenv(name, value, 1);
#endif
}

void unset_parent_env(const char *name)
{
#ifdef _WIN32
    _putenv_s(name, "");
#else
    unsetenv(name);
#endif
}

class ExecCaptureTest : public ::testing::Test
{
  protected:
    void TearDown() override
    {
        taz_exec_capture_free(&cap_);
    }

    taz_exec_capture_t *Cap()
    {
        return &cap_;
    }

  private:
    taz_exec_capture_t cap_{};
};

void append_str(taz_exec_capture_t *cap, taz_exec_stream_t which,
                const std::string &s)
{
    taz_exec_capture_append(cap, which, s.data(), s.size());
}

std::string out_str(const taz_exec_capture_t &cap)
{
    return std::string(reinterpret_cast<const char *>(cap.out), cap.out_len);
}

std::string err_str(const taz_exec_capture_t &cap)
{
    return std::string(reinterpret_cast<const char *>(cap.err), cap.err_len);
}

TEST_F(ExecCaptureTest, UnderCapKeepsAllBytes)
{
    taz_exec_capture_init(Cap(), 10);

    append_str(Cap(), TAZ_EXEC_STREAM_OUT, "abc");

    EXPECT_EQ(out_str(*Cap()), "abc");
    EXPECT_EQ(Cap()->err_len, 0U);
    EXPECT_FALSE(Cap()->truncated);
}

TEST_F(ExecCaptureTest, ExactlyAtCapIsNotTruncated)
{
    taz_exec_capture_init(Cap(), 10);

    append_str(Cap(), TAZ_EXEC_STREAM_OUT, "0123456789");

    EXPECT_EQ(Cap()->out_len, 10U);
    EXPECT_FALSE(Cap()->truncated);
}

TEST_F(ExecCaptureTest, OverCapTruncatesAndStopsGrowth)
{
    taz_exec_capture_init(Cap(), 10);

    append_str(Cap(), TAZ_EXEC_STREAM_OUT, "0123456789ABCDE");

    EXPECT_EQ(Cap()->out_len, 10U);
    EXPECT_EQ(out_str(*Cap()), "0123456789");
    EXPECT_TRUE(Cap()->truncated);
}

TEST_F(ExecCaptureTest, CapIsCombinedAcrossOutAndErr)
{
    taz_exec_capture_init(Cap(), 10);

    append_str(Cap(), TAZ_EXEC_STREAM_OUT, "123456");
    append_str(Cap(), TAZ_EXEC_STREAM_ERR, "abcdef");

    EXPECT_EQ(Cap()->out_len, 6U);
    EXPECT_EQ(Cap()->err_len, 4U);
    EXPECT_EQ(out_str(*Cap()), "123456");
    EXPECT_EQ(err_str(*Cap()), "abcd");
    EXPECT_TRUE(Cap()->truncated);
}

TEST_F(ExecCaptureTest, AppendAfterTruncationLeavesLengthsUnchanged)
{
    taz_exec_capture_init(Cap(), 10);

    append_str(Cap(), TAZ_EXEC_STREAM_OUT, "0123456789ABCDE");
    ASSERT_TRUE(Cap()->truncated);
    const size_t out_len_before = Cap()->out_len;
    const size_t err_len_before = Cap()->err_len;

    append_str(Cap(), TAZ_EXEC_STREAM_OUT, "more");
    append_str(Cap(), TAZ_EXEC_STREAM_ERR, "more");

    EXPECT_EQ(Cap()->out_len, out_len_before);
    EXPECT_EQ(Cap()->err_len, err_len_before);
}

TEST_F(ExecCaptureTest, ZeroLengthAppendIsNoop)
{
    taz_exec_capture_init(Cap(), 10);

    taz_exec_capture_append(Cap(), TAZ_EXEC_STREAM_OUT, "", 0);

    EXPECT_EQ(Cap()->out_len, 0U);
    EXPECT_EQ(Cap()->err_len, 0U);
    EXPECT_FALSE(Cap()->truncated);
}

TEST_F(ExecCaptureTest, FreeOfUntouchedCaptureIsSafe)
{
    taz_exec_capture_init(Cap(), 10);

    taz_exec_capture_free(Cap());
}

// --- taz_exec_apply_identity ------------------------------------------------
//
// Pure option-building: exercised against a bare uv_process_options_t, no
// spawn involved.

TEST(ExecApplyIdentityTest, SwitchSetAppliesUidGidAndFlagsOnPosix)
{
    taz_exec_spec_t spec{};
    spec.switch_identity = true;
    // uv_uid_t/uv_gid_t is a 1-byte stub on Windows (unused there: Windows
    // switches identity with a token instead, but this TU still compiles
    // for that target), so this value must fit an unsigned char on every
    // platform.
    spec.uid = 99;
    spec.gid = 99;
    uv_process_options_t options{};

    taz_exec_apply_identity(&options, &spec);

#ifndef _WIN32
    EXPECT_EQ(options.uid, spec.uid);
    EXPECT_EQ(options.gid, spec.gid);
    EXPECT_NE(options.flags & UV_PROCESS_SETUID, 0U);
    EXPECT_NE(options.flags & UV_PROCESS_SETGID, 0U);
#else
    EXPECT_EQ(options.flags, 0U);
#endif
}

TEST(ExecApplyIdentityTest, SwitchClearTouchesNeitherUidGidNorFlags)
{
    taz_exec_spec_t spec{};
    spec.switch_identity = false;
    spec.uid = 99;
    spec.gid = 99;
    uv_process_options_t options{};

    taz_exec_apply_identity(&options, &spec);

    EXPECT_EQ(options.uid, 0U);
    EXPECT_EQ(options.gid, 0U);
    EXPECT_EQ(options.flags, 0U);
}

TEST(ExecApplyIdentityTest, PreservesFlagsAlreadySetOnOptions)
{
    taz_exec_spec_t spec{};
    spec.switch_identity = true;
    uv_process_options_t options{};
    options.flags = UV_PROCESS_DETACHED;

    taz_exec_apply_identity(&options, &spec);

#ifndef _WIN32
    EXPECT_NE(options.flags & UV_PROCESS_DETACHED, 0U);
    EXPECT_NE(options.flags & UV_PROCESS_SETUID, 0U);
#endif
}

// --- taz_exec_build_env ---------------------------------------------------
//
// Pure: builds the child's environment without spawning anything.

namespace
{

// Every NAME=... entry in env for name, matched exactly.
std::vector<std::string> EnvValues(char **env, const char *name)
{
    std::vector<std::string> values;
    const size_t len = std::strlen(name);
    for (size_t i = 0U; env[i] != nullptr; i++)
    {
        if (std::strncmp(env[i], name, len) == 0 && env[i][len] == '=')
        {
            values.emplace_back(env[i] + len + 1U);
        }
    }
    return values;
}

// The daemon's own value for name; empty when it is unset.
std::vector<std::string> DaemonValues(const char *name)
{
    std::vector<char> value(4096);
    size_t size = value.size();
    if (uv_os_getenv(name, value.data(), &size) != 0)
    {
        return {};
    }
    return {std::string(value.data(), size)};
}

} // namespace

TEST(ExecBuildEnvTest, SwitchedIdentitySetsUserLognameAndHomeOnce)
{
    taz_exec_spec_t spec{};
    spec.switch_identity = true;
    (void)std::snprintf(spec.identity_user, sizeof(spec.identity_user), "%s",
                        "alice");
    (void)std::snprintf(spec.identity_home, sizeof(spec.identity_home), "%s",
                        "/home/alice");
    char **env = nullptr;

    ASSERT_EQ(taz_exec_build_env(&spec, &env), 0);

    EXPECT_EQ(EnvValues(env, "USER"), std::vector<std::string>{"alice"});
    EXPECT_EQ(EnvValues(env, "LOGNAME"), std::vector<std::string>{"alice"});
    EXPECT_EQ(EnvValues(env, "HOME"), std::vector<std::string>{"/home/alice"});
    taz_exec_free_env(env);
}

TEST(ExecBuildEnvTest, RequestEnvOverridesTheIdentityVariables)
{
    taz_exec_spec_t spec{};
    spec.switch_identity = true;
    (void)std::snprintf(spec.identity_user, sizeof(spec.identity_user), "%s",
                        "alice");
    (void)std::snprintf(spec.identity_home, sizeof(spec.identity_home), "%s",
                        "/home/alice");
    taz_v1_KeyValue extra{};
    (void)std::snprintf(extra.key, sizeof(extra.key), "%s", "HOME");
    (void)std::snprintf(extra.value, sizeof(extra.value), "%s", "/custom");
    spec.env = &extra;
    spec.env_count = 1U;
    char **env = nullptr;

    ASSERT_EQ(taz_exec_build_env(&spec, &env), 0);

    EXPECT_EQ(EnvValues(env, "HOME"), std::vector<std::string>{"/custom"});
    EXPECT_EQ(EnvValues(env, "USER"), std::vector<std::string>{"alice"});
    taz_exec_free_env(env);
}

TEST(ExecBuildEnvTest, EmptyHomeBecomesRoot)
{
    taz_exec_spec_t spec{};
    spec.switch_identity = true;
    (void)std::snprintf(spec.identity_user, sizeof(spec.identity_user), "%s",
                        "nohome");
    char **env = nullptr;

    ASSERT_EQ(taz_exec_build_env(&spec, &env), 0);

    EXPECT_EQ(EnvValues(env, "HOME"), std::vector<std::string>{"/"});
    taz_exec_free_env(env);
}

TEST(ExecBuildEnvTest, NoIdentityKeepsTheDaemonsOwnValues)
{
    taz_exec_spec_t spec{};
    (void)std::snprintf(spec.identity_user, sizeof(spec.identity_user), "%s",
                        "alice");
    char **env = nullptr;

    ASSERT_EQ(taz_exec_build_env(&spec, &env), 0);

    EXPECT_EQ(EnvValues(env, "USER"), DaemonValues("USER"));
    EXPECT_EQ(EnvValues(env, "HOME"), DaemonValues("HOME"));
    taz_exec_free_env(env);
}

#ifdef _WIN32

namespace
{

// The current process's own value for a wide env var name, converted to
// UTF-8; empty when it is unset.
std::string OwnEnvVarUtf8(const wchar_t *name)
{
    wchar_t buf[1024];
    const DWORD n =
        GetEnvironmentVariableW(name, buf, static_cast<DWORD>(std::size(buf)));
    if ((n == 0) || (n >= std::size(buf)))
    {
        return std::string();
    }
    const int needed = WideCharToMultiByte(CP_UTF8, 0, buf, static_cast<int>(n),
                                           nullptr, 0, nullptr, nullptr);
    std::string out(static_cast<size_t>(needed), '\0');
    (void)WideCharToMultiByte(CP_UTF8, 0, buf, static_cast<int>(n), out.data(),
                              needed, nullptr, nullptr);
    return out;
}

std::wstring Utf8ToWide(const std::string &utf8)
{
    const int needed = MultiByteToWideChar(
        CP_UTF8, 0, utf8.data(), static_cast<int>(utf8.size()), nullptr, 0);
    std::wstring out(static_cast<size_t>(needed), L'\0');
    (void)MultiByteToWideChar(CP_UTF8, 0, utf8.data(),
                              static_cast<int>(utf8.size()), out.data(),
                              needed);
    return out;
}

// The directory containing the ASan runtime DLL already loaded into this
// process, or empty when this binary isn't ASan-instrumented. Named
// candidates, not a search, since clang-cl's handful of ASan runtime DLL
// names (debug/release) are the only ones that can be mapped into this
// process - no other component here is a DLL.
std::string LoadedAsanRuntimeDirUtf8()
{
    static const wchar_t *const candidates[] = {
        L"clang_rt.asan_dynamic-x86_64.dll",
        L"clang_rt.asan_dbg_dynamic-x86_64.dll",
    };
    for (const wchar_t *name : candidates)
    {
        const HMODULE mod = GetModuleHandleW(name);
        if (mod == nullptr)
        {
            continue;
        }
        wchar_t path[MAX_PATH];
        const DWORD len =
            GetModuleFileNameW(mod, path, static_cast<DWORD>(std::size(path)));
        if ((len == 0) || (len >= std::size(path)))
        {
            continue;
        }
        std::wstring dir(path, len);
        const size_t slash = dir.find_last_of(L"\\/");
        if (slash == std::wstring::npos)
        {
            continue;
        }
        dir.resize(slash);

        const int needed = WideCharToMultiByte(CP_UTF8, 0, dir.data(),
                                               static_cast<int>(dir.size()),
                                               nullptr, 0, nullptr, nullptr);
        std::string out(static_cast<size_t>(needed), '\0');
        (void)WideCharToMultiByte(CP_UTF8, 0, dir.data(),
                                  static_cast<int>(dir.size()), out.data(),
                                  needed, nullptr, nullptr);
        return out;
    }
    return std::string();
}

// A fresh, empty directory under the system temp path, as both its wide
// path (for RemoveDirectoryW) and UTF-8 path (for a PATH override). The
// not-found row needs a real, empty directory so the lookup's failure
// comes from an exhausted search, not an invalid path.
struct EmptyTempDir
{
    std::wstring wide;
    std::string utf8;
    bool valid = false;
};

EmptyTempDir MakeEmptyTempDir()
{
    EmptyTempDir result;
    wchar_t temp[MAX_PATH];
    const DWORD temp_len =
        GetTempPathW(static_cast<DWORD>(std::size(temp)), temp);
    if ((temp_len == 0) || (temp_len >= std::size(temp)))
    {
        return result;
    }
    // The counter keeps two calls within one tick from colliding.
    static unsigned serial = 0;
    result.wide = std::wstring(temp, temp_len) + L"taz-test-empty-" +
                  std::to_wstring(GetCurrentProcessId()) + L"-" +
                  std::to_wstring(GetTickCount64()) + L"-" +
                  std::to_wstring(serial++);
    if (CreateDirectoryW(result.wide.c_str(), nullptr) == 0)
    {
        result.wide.clear();
        return result;
    }
    const int needed = WideCharToMultiByte(CP_UTF8, 0, result.wide.data(),
                                           static_cast<int>(result.wide.size()),
                                           nullptr, 0, nullptr, nullptr);
    result.utf8.resize(static_cast<size_t>(needed));
    (void)WideCharToMultiByte(CP_UTF8, 0, result.wide.data(),
                              static_cast<int>(result.wide.size()),
                              result.utf8.data(), needed, nullptr, nullptr);
    result.valid = true;
    return result;
}

// Splits a captured "cmd /c set" stdout into its NAME=VALUE lines (CRLF or
// LF terminated, blanks dropped).
std::vector<std::string> SplitEnvLines(const std::string &text)
{
    std::vector<std::string> lines;
    size_t start = 0U;
    while (start <= text.size())
    {
        const size_t end = text.find('\n', start);
        std::string line = (end == std::string::npos)
                               ? text.substr(start)
                               : text.substr(start, end - start);
        if (!line.empty() && line.back() == '\r')
        {
            line.pop_back();
        }
        if (!line.empty())
        {
            lines.push_back(line);
        }
        if (end == std::string::npos)
        {
            break;
        }
        start = end + 1U;
    }
    return lines;
}

bool AnyLineStartsWith(const std::vector<std::string> &lines,
                       const std::string &prefix)
{
    return std::any_of(lines.begin(), lines.end(),
                       [&prefix](const std::string &line)
                       { return line.rfind(prefix, 0) == 0; });
}

} // namespace

// These rows duplicate the test process's own token (no second account
// exists on the host yet), so the token's environment block is expected
// to equal the current process's own session values.
class ExecBuildEnvTokenTest : public ::testing::Test
{
  protected:
    void SetUp() override
    {
        std::string reason;
        token_ = OwnPrimaryToken(&reason);
        if (!token_.valid())
        {
            GTEST_SKIP() << reason;
        }
    }

    HANDLE Token() const
    {
        return token_.get();
    }

  private:
    ScopedHandle token_;
};

TEST_F(ExecBuildEnvTokenTest, BaseComesFromTheTokensOwnEnvironmentBlock)
{
    set_parent_env("TAZ_ONLY_IN_DAEMON", "yes");
    taz_exec_spec_t spec{};
    spec.token = Token();
    char **env = nullptr;

    const int rc = taz_exec_build_env(&spec, &env);
    unset_parent_env("TAZ_ONLY_IN_DAEMON");
    ASSERT_EQ(rc, 0);

    EXPECT_EQ(EnvValues(env, "USERPROFILE"),
              std::vector<std::string>{OwnEnvVarUtf8(L"USERPROFILE")});
    EXPECT_EQ(EnvValues(env, "USERNAME"),
              std::vector<std::string>{OwnEnvVarUtf8(L"USERNAME")});
    EXPECT_TRUE(EnvValues(env, "TAZ_ONLY_IN_DAEMON").empty());
    EXPECT_TRUE(EnvValues(env, "USER").empty());
    EXPECT_TRUE(EnvValues(env, "LOGNAME").empty());
    EXPECT_TRUE(EnvValues(env, "HOME").empty());
    // CreateEnvironmentBlock's machine-wide half doesn't carry SystemRoot on
    // every host; ensure_system_root backfills it (CreateProcessAsUserW's
    // child otherwise dies immediately with STATUS_DLL_NOT_FOUND).
    EXPECT_EQ(EnvValues(env, "SystemRoot"),
              std::vector<std::string>{OwnEnvVarUtf8(L"SystemRoot")});
    taz_exec_free_env(env);
}

TEST_F(ExecBuildEnvTokenTest, RequestEnvOverridesTheTokenBase)
{
    taz_exec_spec_t spec{};
    spec.token = Token();
    taz_v1_KeyValue extra{};
    (void)std::snprintf(extra.key, sizeof(extra.key), "%s", "USERPROFILE");
    (void)std::snprintf(extra.value, sizeof(extra.value), "%s", "C:\\custom");
    spec.env = &extra;
    spec.env_count = 1U;
    char **env = nullptr;

    ASSERT_EQ(taz_exec_build_env(&spec, &env), 0);

    EXPECT_EQ(EnvValues(env, "USERPROFILE"),
              std::vector<std::string>{"C:\\custom"});
    EXPECT_EQ(EnvValues(env, "USERNAME"),
              std::vector<std::string>{OwnEnvVarUtf8(L"USERNAME")});
    taz_exec_free_env(env);
}

#endif // _WIN32

// --- taz_exec_start -------------------------------------------------------
//
// The cross-platform child under test is the test binary itself, re-invoked
// with a gtest filter that matches nothing: it runs to completion almost
// instantly, exits 0, and still prints a handful of lines to stdout.

struct ExecOutcome
{
    bool called = false;
    int64_t exit_status = -1;
    int term_signal = 0;
    std::string out;
    std::string err;
    bool timed_out = false;
    bool truncated = false;
    bool cancelled = false;
};

void record_outcome(const taz_exec_result_t *result, void *arg)
{
    auto *outcome = static_cast<ExecOutcome *>(arg);

    outcome->called = true;
    outcome->exit_status = result->exit_status;
    outcome->term_signal = result->term_signal;
    outcome->out.assign(reinterpret_cast<const char *>(result->out),
                        result->out_len);
    outcome->err.assign(reinterpret_cast<const char *>(result->err),
                        result->err_len);
    outcome->timed_out = result->timed_out;
    outcome->truncated = result->truncated;
    outcome->cancelled = result->cancelled;
}

std::string self_exe_path()
{
    char buf[4096];
    size_t size = sizeof(buf);
    const int rc = uv_exepath(buf, &size);
    if (rc != 0)
    {
        return std::string();
    }
    return std::string(buf, size);
}

class ExecSpawnTest : public ::testing::Test
{
  protected:
    void SetUp() override
    {
        ASSERT_EQ(uv_loop_init(&loop_), 0);
        exe_ = self_exe_path();
        ASSERT_FALSE(exe_.empty());
    }

    void TearDown() override
    {
#ifdef _WIN32
        taz_exec_set_pre_win8_for_tests(-1);
#endif
        EXPECT_EQ(uv_run(&loop_, UV_RUN_DEFAULT), 0);
        EXPECT_EQ(uv_loop_close(&loop_), 0);
    }

    uv_loop_t *Loop()
    {
        return &loop_;
    }

    const std::string &Exe() const
    {
        return exe_;
    }

  private:
    uv_loop_t loop_{};
    std::string exe_;
#ifdef _WIN32
    ScopedAsUserProcs as_user_procs_;
#endif
};

TEST_F(ExecSpawnTest, SuccessfulSpawnCallsOnDoneOnceWithOutput)
{
    const char *const args[] = {"--gtest_filter=NoSuchSuite.*"};
    taz_exec_spec_t spec{};
    spec.file = Exe().c_str();
    spec.args = args;
    spec.args_count = 1;
    spec.max_output_bytes = 1U << 20;

    ExecOutcome outcome;
    taz_exec_t *x = nullptr;
    ASSERT_EQ(taz_exec_start(Loop(), &spec, record_outcome, &outcome, &x), 0);
    // x is only valid up to uv_run below (on_done's close_all frees it), so
    // taz_exec_as_user must be read now, not after.
    EXPECT_FALSE(taz_exec_as_user(x));

    ASSERT_EQ(uv_run(Loop(), UV_RUN_DEFAULT), 0);

    EXPECT_TRUE(outcome.called);
    EXPECT_EQ(outcome.exit_status, 0);
    EXPECT_FALSE(outcome.out.empty());
    EXPECT_FALSE(outcome.timed_out);
    EXPECT_FALSE(outcome.truncated);
}

TEST_F(ExecSpawnTest, OutputCapTruncatesButChildIsStillReaped)
{
    const char *const args[] = {"--gtest_filter=NoSuchSuite.*"};
    taz_exec_spec_t spec{};
    spec.file = Exe().c_str();
    spec.args = args;
    spec.args_count = 1;
    spec.max_output_bytes = 5;

    ExecOutcome outcome;
    taz_exec_t *x = nullptr;
    ASSERT_EQ(taz_exec_start(Loop(), &spec, record_outcome, &outcome, &x), 0);

    ASSERT_EQ(uv_run(Loop(), UV_RUN_DEFAULT), 0);

    EXPECT_TRUE(outcome.called);
    EXPECT_TRUE(outcome.truncated);
    EXPECT_LE(outcome.out.size() + outcome.err.size(), 5U);
}

TEST_F(ExecSpawnTest, NonexistentFileReturnsErrorWithoutCallback)
{
    const std::string missing = Exe() + "-taz-test-does-not-exist";
    taz_exec_spec_t spec{};
    spec.file = missing.c_str();
    spec.max_output_bytes = 1024;

    ExecOutcome outcome;
    taz_exec_t *x = nullptr;
    EXPECT_NE(taz_exec_start(Loop(), &spec, record_outcome, &outcome, &x), 0);
    EXPECT_FALSE(outcome.called);
}

TEST_F(ExecSpawnTest, NonexistentCwdReturnsError)
{
    taz_exec_spec_t spec{};
    spec.file = Exe().c_str();
    spec.cwd = "/taz-test-cwd-does-not-exist";
    spec.max_output_bytes = 1024;

    ExecOutcome outcome;
    taz_exec_t *x = nullptr;
    EXPECT_NE(taz_exec_start(Loop(), &spec, record_outcome, &outcome, &x), 0);
    EXPECT_FALSE(outcome.called);
}

// --- a non-NULL token ---------------------------------------------------
//
// On POSIX taz_exec_start still has no token-aware spawn path, so this stays
// purely defensive: close whatever it was handed and refuse it, rather than
// spawn with it ignored or leak it.
//
// On Windows a non-NULL token enters spawn_as_user. A handle
// that is not a real token (here, a plain event) makes LoadUserProfileW fail
// before anything is spawned, so the row instead proves: a non-UV_ENOTSUP
// UV_E* code, no callback, nothing spawned, and the token closed once the
// loop has run the close callbacks close_all schedules
// (close_all -> on_handle_closed -> taz_run_as_token_close).

#ifdef _WIN32
TEST_F(ExecSpawnTest, NonNullTokenFailsSpawnAsUserAndClosesTheToken)
{
    HANDLE token = CreateEventW(nullptr, TRUE, FALSE, nullptr);
    ASSERT_NE(token, nullptr);
    const HandleCloseWatch watch(token);
    ASSERT_TRUE(watch.armed());

    taz_exec_spec_t spec{};
    spec.file = Exe().c_str();
    spec.token = token;
    spec.max_output_bytes = 1024;

    ExecOutcome outcome;
    taz_exec_t *x = nullptr;
    const int rc = taz_exec_start(Loop(), &spec, record_outcome, &outcome, &x);
    EXPECT_NE(rc, 0);
    EXPECT_NE(rc, UV_ENOTSUP);
    EXPECT_FALSE(outcome.called);
    EXPECT_EQ(x, nullptr);

    ASSERT_EQ(uv_run(Loop(), UV_RUN_DEFAULT), 0);

    EXPECT_FALSE(watch.StillOpen());
}

TEST_F(ExecSpawnTest, OwnTokenSpawnSucceedsAndMarksAsUser)
{
    std::string reason;
    ScopedHandle token = OwnPrimaryToken(&reason);
    if (!token.valid())
    {
        GTEST_SKIP() << reason;
    }
    const std::string username = OwnEnvVarUtf8(L"USERNAME");
    ASSERT_FALSE(username.empty());

    // The spawned child is this same test binary, so under an ASan build it
    // needs the ASan runtime DLL's directory on its PATH; the duplicated
    // token's own default profile PATH (the child's base environment comes
    // from the token alone) has no reason to carry it. Request
    // env overrides the token base, same as any other caller supplying a
    // PATH the target identity should use.
    const std::string asan_dir = LoadedAsanRuntimeDirUtf8();
    taz_v1_KeyValue env[1];
    if (!asan_dir.empty())
    {
        (void)std::snprintf(env[0].key, sizeof(env[0].key), "PATH");
        (void)std::snprintf(env[0].value, sizeof(env[0].value), "%s",
                            asan_dir.c_str());
    }

    const char *const args[] = {"--gtest_filter=NoSuchSuite.*"};
    taz_exec_spec_t spec{};
    spec.file = Exe().c_str();
    spec.args = args;
    spec.args_count = 1;
    spec.max_output_bytes = 1U << 20;
    spec.token = token.release();
    if (!asan_dir.empty())
    {
        spec.env = env;
        spec.env_count = 1;
    }
    (void)std::snprintf(spec.identity_user, sizeof(spec.identity_user), "%s",
                        username.c_str());

    ExecOutcome outcome;
    taz_exec_t *x = nullptr;
    ASSERT_EQ(taz_exec_start(Loop(), &spec, record_outcome, &outcome, &x), 0);
    // x is only valid up to uv_run below (on_done's close_all frees it), so
    // taz_exec_as_user/taz_exec_pid must be read now, not after.
    EXPECT_TRUE(taz_exec_as_user(x));
    EXPECT_NE(taz_exec_pid(x), 0U);

    ASSERT_EQ(uv_run(Loop(), UV_RUN_DEFAULT), 0);

    EXPECT_TRUE(outcome.called);
    EXPECT_EQ(outcome.exit_status, 0);
    EXPECT_FALSE(outcome.out.empty());
    EXPECT_FALSE(outcome.timed_out);
    EXPECT_FALSE(outcome.truncated);
}

// --- failure before/at CreateProcessAsUserW -----------------------------

// The child is created suspended and only resumed once it is in its Job
// Object, so a failed assignment must end it before it ever runs: the
// marker file its command line would write must never appear.
TEST_F(ExecSpawnTest, JobAssignmentFailureNeverRunsTheChild)
{
    std::string reason;
    ScopedHandle owned = OwnPrimaryToken(&reason);
    if (!owned.valid())
    {
        GTEST_SKIP() << reason;
    }
    const std::string username = OwnEnvVarUtf8(L"USERNAME");
    ASSERT_FALSE(username.empty());
    const std::string system_root = OwnEnvVarUtf8(L"SystemRoot");
    ASSERT_FALSE(system_root.empty());
    const EmptyTempDir dir = MakeEmptyTempDir();
    ASSERT_TRUE(dir.valid);
    const std::wstring marker = dir.wide + L"\\ran.txt";
    const std::string cmd = system_root + "\\System32\\cmd.exe";
    const std::string script = "echo ran> \"" + dir.utf8 + "\\ran.txt\"";
    const char *const args[] = {"/c", script.c_str()};
    const HandleCloseWatch watch(owned.get());
    ASSERT_TRUE(watch.armed());

    struct ScopedAssignJobFailure
    {
        ScopedAssignJobFailure()
        {
            taz_exec_set_assign_job_for_tests(
                [](void *, void *) -> int
                {
                    SetLastError(ERROR_ACCESS_DENIED);
                    return 0;
                });
        }
        ~ScopedAssignJobFailure()
        {
            taz_exec_set_assign_job_for_tests(nullptr);
        }
        ScopedAssignJobFailure(const ScopedAssignJobFailure &) = delete;
        ScopedAssignJobFailure &
        operator=(const ScopedAssignJobFailure &) = delete;
    };
    const ScopedAssignJobFailure failure;

    taz_exec_spec_t spec{};
    spec.file = cmd.c_str();
    spec.args = args;
    spec.args_count = 2;
    spec.max_output_bytes = 1024;
    spec.token = owned.release();
    (void)std::snprintf(spec.identity_user, sizeof(spec.identity_user), "%s",
                        username.c_str());

    ExecOutcome outcome;
    taz_exec_t *x = nullptr;
    const int rc = taz_exec_start(Loop(), &spec, record_outcome, &outcome, &x);
    EXPECT_EQ(rc, uv_translate_sys_error(ERROR_ACCESS_DENIED));
    EXPECT_FALSE(outcome.called);
    EXPECT_EQ(x, nullptr);

    ASSERT_EQ(uv_run(Loop(), UV_RUN_DEFAULT), 0);
    EXPECT_FALSE(watch.StillOpen());

    std::this_thread::sleep_for(std::chrono::milliseconds(500));
    EXPECT_EQ(GetFileAttributesW(marker.c_str()), INVALID_FILE_ATTRIBUTES);
    (void)DeleteFileW(marker.c_str());
    (void)RemoveDirectoryW(dir.wide.c_str());
}

TEST_F(ExecSpawnTest, NonexistentFileFailsSpawnAsUserAndClosesTheToken)
{
    std::string reason;
    ScopedHandle owned = OwnPrimaryToken(&reason);
    if (!owned.valid())
    {
        GTEST_SKIP() << reason;
    }
    const std::string username = OwnEnvVarUtf8(L"USERNAME");
    ASSERT_FALSE(username.empty());
    const HandleCloseWatch watch(owned.get());
    ASSERT_TRUE(watch.armed());

    const std::string missing = Exe() + "-taz-test-does-not-exist";
    taz_exec_spec_t spec{};
    spec.file = missing.c_str();
    spec.max_output_bytes = 1024;
    spec.token = owned.release();
    (void)std::snprintf(spec.identity_user, sizeof(spec.identity_user), "%s",
                        username.c_str());

    ExecOutcome outcome;
    taz_exec_t *x = nullptr;
    const int rc = taz_exec_start(Loop(), &spec, record_outcome, &outcome, &x);
    EXPECT_EQ(rc, UV_ENOENT);
    EXPECT_FALSE(outcome.called);
    EXPECT_EQ(x, nullptr);

    ASSERT_EQ(uv_run(Loop(), UV_RUN_DEFAULT), 0);

    EXPECT_FALSE(watch.StillOpen());
}

// A bare file name, so the path search runs too.
TEST_F(ExecSpawnTest, MissingAsUserFunctionFailsTheSpawnWithEnosys)
{
    std::string reason;
    if (!OwnPrimaryToken(&reason).valid())
    {
        GTEST_SKIP() << reason;
    }
    const std::string username = OwnEnvVarUtf8(L"USERNAME");
    ASSERT_FALSE(username.empty());

    for (const taz_win32_proc_id_t id : AS_USER_PROCS)
    {
        SCOPED_TRACE(static_cast<int>(id));
        ScopedHandle owned = OwnPrimaryToken(&reason);
        ASSERT_TRUE(owned.valid()) << reason;
        const HandleCloseWatch watch(owned.get());
        ASSERT_TRUE(watch.armed());

        const char *const args[] = {"/c", "exit 0"};
        taz_exec_spec_t spec{};
        spec.file = "cmd.exe";
        spec.args = args;
        spec.args_count = 2;
        spec.max_output_bytes = 1024;
        spec.token = owned.release();
        (void)std::snprintf(spec.identity_user, sizeof(spec.identity_user),
                            "%s", username.c_str());

        ExecOutcome outcome;
        taz_exec_t *x = nullptr;
        taz_win32_set_missing_for_tests(id, 1);
        const int rc =
            taz_exec_start(Loop(), &spec, record_outcome, &outcome, &x);
        taz_win32_set_missing_for_tests(id, 0);
        EXPECT_EQ(rc, UV_ENOSYS);
        EXPECT_EQ(x, nullptr);

        ASSERT_EQ(uv_run(Loop(), UV_RUN_DEFAULT), 0);
        EXPECT_FALSE(outcome.called);
        EXPECT_FALSE(watch.StillOpen());
    }
}

// --- file resolution along the child's own PATH -----------------------

TEST_F(ExecSpawnTest, BareNameResolvesAlongTheChildsOwnPathNotTheDaemons)
{
    std::string reason;
    ScopedHandle token = OwnPrimaryToken(&reason);
    if (!token.valid())
    {
        GTEST_SKIP() << reason;
    }
    const std::string username = OwnEnvVarUtf8(L"USERNAME");
    ASSERT_FALSE(username.empty());
    const std::string system_root = OwnEnvVarUtf8(L"SystemRoot");
    ASSERT_FALSE(system_root.empty());
    const std::string system32 = system_root + "\\System32";

    taz_v1_KeyValue env[1];
    (void)std::snprintf(env[0].key, sizeof(env[0].key), "PATH");
    (void)std::snprintf(env[0].value, sizeof(env[0].value), "%s",
                        system32.c_str());

    taz_exec_spec_t spec{};
    spec.file = "whoami";
    spec.env = env;
    spec.env_count = 1;
    spec.max_output_bytes = 1024;
    spec.token = token.release();
    (void)std::snprintf(spec.identity_user, sizeof(spec.identity_user), "%s",
                        username.c_str());

    ExecOutcome outcome;
    taz_exec_t *x = nullptr;
    ASSERT_EQ(taz_exec_start(Loop(), &spec, record_outcome, &outcome, &x), 0);

    ASSERT_EQ(uv_run(Loop(), UV_RUN_DEFAULT), 0);

    EXPECT_TRUE(outcome.called);
    EXPECT_EQ(outcome.exit_status, 0);
    EXPECT_FALSE(outcome.out.empty());
}

TEST_F(ExecSpawnTest, BareNameNotOnChildsPathIsEnoent)
{
    std::string reason;
    ScopedHandle token = OwnPrimaryToken(&reason);
    if (!token.valid())
    {
        GTEST_SKIP() << reason;
    }
    const std::string username = OwnEnvVarUtf8(L"USERNAME");
    ASSERT_FALSE(username.empty());
    const EmptyTempDir empty_dir = MakeEmptyTempDir();
    ASSERT_TRUE(empty_dir.valid);

    taz_v1_KeyValue env[1];
    (void)std::snprintf(env[0].key, sizeof(env[0].key), "PATH");
    (void)std::snprintf(env[0].value, sizeof(env[0].value), "%s",
                        empty_dir.utf8.c_str());

    taz_exec_spec_t spec{};
    spec.file = "whoami";
    spec.env = env;
    spec.env_count = 1;
    spec.max_output_bytes = 1024;
    spec.token = token.release();
    (void)std::snprintf(spec.identity_user, sizeof(spec.identity_user), "%s",
                        username.c_str());

    ExecOutcome outcome;
    taz_exec_t *x = nullptr;
    const int rc = taz_exec_start(Loop(), &spec, record_outcome, &outcome, &x);
    EXPECT_EQ(rc, UV_ENOENT);
    EXPECT_FALSE(outcome.called);
    EXPECT_EQ(x, nullptr);

    ASSERT_EQ(uv_run(Loop(), UV_RUN_DEFAULT), 0);

    (void)RemoveDirectoryW(empty_dir.wide.c_str());
}

// cmd.exe copied to <fresh temp dir>\<rel>, for the working-directory rows
// below (cmd.exe, not whoami.exe: "/c exit 7" needs none of the MUI
// resources a copy outside System32 loses). The copy and the directories
// made for it are removed on scope exit.
class ScopedProgramCopy
{
  public:
    explicit ScopedProgramCopy(const std::wstring &rel)
    {
        const EmptyTempDir root = MakeEmptyTempDir();
        if (!root.valid)
        {
            return;
        }
        root_ = root.wide;
        root_utf8_ = root.utf8;
        std::wstring dir = root_;
        size_t start = 0;
        for (size_t sep = rel.find(L'\\'); sep != std::wstring::npos;
             sep = rel.find(L'\\', start))
        {
            dir += L"\\" + rel.substr(start, sep - start);
            if (CreateDirectoryW(dir.c_str(), nullptr) == 0)
            {
                return;
            }
            dirs_.push_back(dir);
            start = sep + 1;
        }
        wchar_t system32[MAX_PATH];
        const UINT len = GetSystemDirectoryW(
            system32, static_cast<UINT>(std::size(system32)));
        if ((len == 0) || (len >= std::size(system32)))
        {
            return;
        }
        file_ = root_ + L"\\" + rel;
        valid_ = CopyFileW((std::wstring(system32, len) + L"\\cmd.exe").c_str(),
                           file_.c_str(), TRUE) != 0;
    }
    ~ScopedProgramCopy()
    {
        if (valid_)
        {
            (void)DeleteFileW(file_.c_str());
        }
        for (auto it = dirs_.rbegin(); it != dirs_.rend(); ++it)
        {
            (void)RemoveDirectoryW(it->c_str());
        }
        if (!root_.empty())
        {
            (void)RemoveDirectoryW(root_.c_str());
        }
    }
    ScopedProgramCopy(const ScopedProgramCopy &) = delete;
    ScopedProgramCopy &operator=(const ScopedProgramCopy &) = delete;

    bool valid() const
    {
        return valid_;
    }
    const std::string &RootUtf8() const
    {
        return root_utf8_;
    }

  private:
    std::wstring root_;
    std::string root_utf8_;
    std::vector<std::wstring> dirs_;
    std::wstring file_;
    bool valid_ = false;
};

// Both spawn paths must find the same program: like uv_spawn, a bare name
// is looked up in the working directory before the child's PATH, and a
// relative path is taken relative to the working directory.
void ExpectAsUserRunsCopyFromWorkingDir(uv_loop_t *loop, const char *file,
                                        const ScopedProgramCopy &copy)
{
    std::string reason;
    ScopedHandle token = OwnPrimaryToken(&reason);
    if (!token.valid())
    {
        GTEST_SKIP() << reason;
    }
    const std::string username = OwnEnvVarUtf8(L"USERNAME");
    ASSERT_FALSE(username.empty());
    ASSERT_TRUE(copy.valid());
    const EmptyTempDir empty_dir = MakeEmptyTempDir();
    ASSERT_TRUE(empty_dir.valid);

    taz_v1_KeyValue env[1];
    (void)std::snprintf(env[0].key, sizeof(env[0].key), "PATH");
    (void)std::snprintf(env[0].value, sizeof(env[0].value), "%s",
                        empty_dir.utf8.c_str());
    const char *const args[] = {"/c", "exit", "7"};

    taz_exec_spec_t spec{};
    spec.file = file;
    spec.args = args;
    spec.args_count = 3;
    spec.cwd = copy.RootUtf8().c_str();
    spec.env = env;
    spec.env_count = 1;
    spec.max_output_bytes = 1024;
    spec.token = token.release();
    (void)std::snprintf(spec.identity_user, sizeof(spec.identity_user), "%s",
                        username.c_str());

    ExecOutcome outcome;
    taz_exec_t *x = nullptr;
    ASSERT_EQ(taz_exec_start(loop, &spec, record_outcome, &outcome, &x), 0);
    ASSERT_EQ(uv_run(loop, UV_RUN_DEFAULT), 0);

    EXPECT_TRUE(outcome.called);
    EXPECT_EQ(outcome.exit_status, 7);
}

TEST_F(ExecSpawnTest, BareNameResolvesInTheWorkingDirectoryFirst)
{
    const ScopedProgramCopy copy(L"taz-cwd-probe.exe");
    ExpectAsUserRunsCopyFromWorkingDir(Loop(), "taz-cwd-probe", copy);
}

TEST_F(ExecSpawnTest, RelativePathResolvesAgainstTheWorkingDirectory)
{
    const ScopedProgramCopy copy(L"bin\\taz-cwd-probe.exe");
    ExpectAsUserRunsCopyFromWorkingDir(Loop(), "bin\\taz-cwd-probe.exe", copy);
}

// --- quoting/command-line overflow -------------------------------------

TEST_F(ExecSpawnTest, HugeArgumentFailsSpawnAsUserWithE2bigAndClosesTheToken)
{
    std::string reason;
    ScopedHandle owned = OwnPrimaryToken(&reason);
    if (!owned.valid())
    {
        GTEST_SKIP() << reason;
    }
    const std::string username = OwnEnvVarUtf8(L"USERNAME");
    ASSERT_FALSE(username.empty());
    const HandleCloseWatch watch(owned.get());
    ASSERT_TRUE(watch.armed());

    const std::string huge(40000, 'a');
    const char *const args[] = {huge.c_str()};
    taz_exec_spec_t spec{};
    spec.file = Exe().c_str();
    spec.args = args;
    spec.args_count = 1;
    spec.max_output_bytes = 1024;
    spec.token = owned.release();
    (void)std::snprintf(spec.identity_user, sizeof(spec.identity_user), "%s",
                        username.c_str());

    ExecOutcome outcome;
    taz_exec_t *x = nullptr;
    const int rc = taz_exec_start(Loop(), &spec, record_outcome, &outcome, &x);
    EXPECT_EQ(rc, UV_E2BIG);
    EXPECT_FALSE(outcome.called);
    EXPECT_EQ(x, nullptr);

    ASSERT_EQ(uv_run(Loop(), UV_RUN_DEFAULT), 0);

    EXPECT_FALSE(watch.StillOpen());
}

// --- env rows through a real child -------------------------------------

TEST_F(ExecSpawnTest, ChildEnvReflectsTokenBaseOverrideAndSystemRootBackfill)
{
    std::string reason;
    ScopedHandle token = OwnPrimaryToken(&reason);
    if (!token.valid())
    {
        GTEST_SKIP() << reason;
    }
    const std::string username = OwnEnvVarUtf8(L"USERNAME");
    ASSERT_FALSE(username.empty());
    const std::string system_root = OwnEnvVarUtf8(L"SystemRoot");
    ASSERT_FALSE(system_root.empty());
    const std::string own_userprofile = OwnEnvVarUtf8(L"USERPROFILE");
    ASSERT_FALSE(own_userprofile.empty());
    const std::string cmd_exe = system_root + "\\System32\\cmd.exe";

    taz_v1_KeyValue env[1];
    (void)std::snprintf(env[0].key, sizeof(env[0].key), "USERPROFILE");
    (void)std::snprintf(env[0].value, sizeof(env[0].value), "%s", "C:\\custom");

    const char *const args[] = {"/c", "set"};
    taz_exec_spec_t spec{};
    spec.file = cmd_exe.c_str();
    spec.args = args;
    spec.args_count = std::size(args);
    spec.env = env;
    spec.env_count = 1;
    spec.max_output_bytes = 1U << 16;
    spec.token = token.release();
    (void)std::snprintf(spec.identity_user, sizeof(spec.identity_user), "%s",
                        username.c_str());

    ExecOutcome outcome;
    taz_exec_t *x = nullptr;
    ASSERT_EQ(taz_exec_start(Loop(), &spec, record_outcome, &outcome, &x), 0);

    ASSERT_EQ(uv_run(Loop(), UV_RUN_DEFAULT), 0);

    ASSERT_TRUE(outcome.called);
    ASSERT_EQ(outcome.exit_status, 0);
    const std::vector<std::string> lines = SplitEnvLines(outcome.out);
    EXPECT_TRUE(std::find(lines.begin(), lines.end(),
                          "USERPROFILE=C:\\custom") != lines.end());
    EXPECT_FALSE(AnyLineStartsWith(lines, "USER="));
    EXPECT_TRUE(AnyLineStartsWith(lines, "SystemRoot="));
}

// CreateProcess documents that an environment block must be sorted by name,
// case-insensitively. The token's own block already is; request entries
// that sort before and after it must land in order too, not appended.
TEST_F(ExecSpawnTest, ChildEnvBlockIsSortedByName)
{
    std::string reason;
    ScopedHandle token = OwnPrimaryToken(&reason);
    if (!token.valid())
    {
        GTEST_SKIP() << reason;
    }
    const std::string username = OwnEnvVarUtf8(L"USERNAME");
    ASSERT_FALSE(username.empty());

    // The child is this test binary again (see EchoEnvOnStartup); under ASan
    // it needs the runtime DLL's directory on its PATH.
    const std::string asan_dir = LoadedAsanRuntimeDirUtf8();
    std::vector<taz_v1_KeyValue> env(3);
    (void)std::snprintf(env[0].key, sizeof(env[0].key),
                        "TAZ_TEST_ECHO_ENV_VAR");
    (void)std::snprintf(env[0].value, sizeof(env[0].value), "*");
    (void)std::snprintf(env[1].key, sizeof(env[1].key), "zzz_taz_sort_last");
    (void)std::snprintf(env[1].value, sizeof(env[1].value), "1");
    (void)std::snprintf(env[2].key, sizeof(env[2].key), "AAA_TAZ_SORT_FIRST");
    (void)std::snprintf(env[2].value, sizeof(env[2].value), "1");
    if (!asan_dir.empty())
    {
        taz_v1_KeyValue path{};
        (void)std::snprintf(path.key, sizeof(path.key), "PATH");
        (void)std::snprintf(path.value, sizeof(path.value), "%s",
                            asan_dir.c_str());
        env.push_back(path);
    }

    taz_exec_spec_t spec{};
    spec.file = Exe().c_str();
    spec.env = env.data();
    spec.env_count = env.size();
    spec.max_output_bytes = 1U << 16;
    spec.token = token.release();
    (void)std::snprintf(spec.identity_user, sizeof(spec.identity_user), "%s",
                        username.c_str());

    ExecOutcome outcome;
    taz_exec_t *x = nullptr;
    ASSERT_EQ(taz_exec_start(Loop(), &spec, record_outcome, &outcome, &x), 0);
    ASSERT_EQ(uv_run(Loop(), UV_RUN_DEFAULT), 0);
    ASSERT_TRUE(outcome.called);
    ASSERT_EQ(outcome.exit_status, 0);

    std::vector<std::wstring> names;
    for (const std::string &line : SplitEnvLines(outcome.out))
    {
        names.push_back(Utf8ToWide(line));
    }
    EXPECT_NE(std::find(names.begin(), names.end(), L"AAA_TAZ_SORT_FIRST"),
              names.end());
    EXPECT_NE(std::find(names.begin(), names.end(), L"zzz_taz_sort_last"),
              names.end());
    for (size_t i = 1; i < names.size(); i++)
    {
        EXPECT_NE(CompareStringOrdinal(names[i - 1].c_str(),
                                       static_cast<int>(names[i - 1].size()),
                                       names[i].c_str(),
                                       static_cast<int>(names[i].size()), TRUE),
                  CSTR_GREATER_THAN)
            << "out of order at " << i;
    }
}

// A daemon started without std handles has CRT fds 0-2 free, so a pipe's
// daemon end gets one of them; uv_pipe_open duplicates such a handle and
// leaves the fd open, which the spawn must close again rather than leak
// (and keep, say, stdin aliased to a closed pipe).
TEST_F(ExecSpawnTest, AsUserSpawnHandsBackAFreeStdioFd)
{
    std::string reason;
    ScopedHandle token = OwnPrimaryToken(&reason);
    if (!token.valid())
    {
        GTEST_SKIP() << reason;
    }
    const std::string username = OwnEnvVarUtf8(L"USERNAME");
    ASSERT_FALSE(username.empty());
    const std::string system_root = OwnEnvVarUtf8(L"SystemRoot");
    ASSERT_FALSE(system_root.empty());
    const std::string cmd_exe = system_root + "\\System32\\cmd.exe";
    const char *const args[] = {"/c", "exit", "0"};

    const int saved_stdin = _dup(0);
    ASSERT_GE(saved_stdin, 0);
    ASSERT_EQ(_close(0), 0);

    taz_exec_spec_t spec{};
    spec.file = cmd_exe.c_str();
    spec.args = args;
    spec.args_count = std::size(args);
    spec.max_output_bytes = 1024;
    spec.token = token.release();
    (void)std::snprintf(spec.identity_user, sizeof(spec.identity_user), "%s",
                        username.c_str());

    ExecOutcome outcome;
    taz_exec_t *x = nullptr;
    const int rc = taz_exec_start(Loop(), &spec, record_outcome, &outcome, &x);
    if (rc == 0)
    {
        EXPECT_EQ(uv_run(Loop(), UV_RUN_DEFAULT), 0);
    }

    // fd 0 is free again exactly when the next new fd takes it.
    const int probe = _open("NUL", _O_RDONLY);
    EXPECT_EQ(probe, 0);
    if (probe >= 0)
    {
        (void)_close(probe);
    }
    EXPECT_EQ(_dup2(saved_stdin, 0), 0);
    (void)_close(saved_stdin);

    ASSERT_EQ(rc, 0);
    EXPECT_TRUE(outcome.called);
    EXPECT_EQ(outcome.exit_status, 0);
}

// --- timeout, cancel and tree kill on the as-user path ------------------
//
// taz_test_sleeper sleeps 60 s with no shell involved. tree_kill and the
// timeout timer only ever touch x->job, which is set up identically for
// this path and the plain uv_spawn path - these rows prove that sharing
// actually holds for a CreateProcessAsUserW child, not just that the mechanism
// exists elsewhere.

TEST_F(ExecSpawnTest, TimeoutKillsAsUserChildAndSetsTimedOut)
{
    std::string reason;
    ScopedHandle token = OwnPrimaryToken(&reason);
    if (!token.valid())
    {
        GTEST_SKIP() << reason;
    }
    const std::string username = OwnEnvVarUtf8(L"USERNAME");
    ASSERT_FALSE(username.empty());
    // taz_test_sleeper.exe is built with the same flags as this binary, so
    // under windows-asan it needs the ASan runtime DLL's directory on its
    // PATH too (see OwnTokenSpawnSucceedsAndMarksAsUser) - without
    // it the child dies at once with STATUS_DLL_NOT_FOUND, which finishes
    // (and so un-arms the timer) long before timeout_ms ever elapses.
    const std::string asan_dir = LoadedAsanRuntimeDirUtf8();
    taz_v1_KeyValue env[1];

    taz_exec_spec_t spec{};
    spec.file = taz_test_helper("taz_test_sleeper");
    spec.max_output_bytes = 1024;
    spec.timeout_ms = 300;
    spec.token = token.release();
    (void)std::snprintf(spec.identity_user, sizeof(spec.identity_user), "%s",
                        username.c_str());
    if (!asan_dir.empty())
    {
        (void)std::snprintf(env[0].key, sizeof(env[0].key), "PATH");
        (void)std::snprintf(env[0].value, sizeof(env[0].value), "%s",
                            asan_dir.c_str());
        spec.env = env;
        spec.env_count = 1;
    }

    ExecOutcome outcome;
    taz_exec_t *x = nullptr;
    ASSERT_EQ(taz_exec_start(Loop(), &spec, record_outcome, &outcome, &x), 0);

    auto start = std::chrono::steady_clock::now();
    ASSERT_EQ(uv_run(Loop(), UV_RUN_DEFAULT), 0);
    auto elapsed = std::chrono::steady_clock::now() - start;

    EXPECT_TRUE(outcome.called);
    EXPECT_TRUE(outcome.timed_out);
    EXPECT_FALSE(outcome.cancelled);
    EXPECT_LT(elapsed, std::chrono::seconds(10));
}

TEST_F(ExecSpawnTest, CancelKillsAsUserChildAndSetsCancelled)
{
    std::string reason;
    ScopedHandle token = OwnPrimaryToken(&reason);
    if (!token.valid())
    {
        GTEST_SKIP() << reason;
    }
    const std::string username = OwnEnvVarUtf8(L"USERNAME");
    ASSERT_FALSE(username.empty());
    const std::string asan_dir = LoadedAsanRuntimeDirUtf8();
    taz_v1_KeyValue env[1];

    taz_exec_spec_t spec{};
    spec.file = taz_test_helper("taz_test_sleeper");
    spec.max_output_bytes = 1024;
    spec.token = token.release();
    (void)std::snprintf(spec.identity_user, sizeof(spec.identity_user), "%s",
                        username.c_str());
    if (!asan_dir.empty())
    {
        (void)std::snprintf(env[0].key, sizeof(env[0].key), "PATH");
        (void)std::snprintf(env[0].value, sizeof(env[0].value), "%s",
                            asan_dir.c_str());
        spec.env = env;
        spec.env_count = 1;
    }

    ExecOutcome outcome;
    taz_exec_t *x = nullptr;
    ASSERT_EQ(taz_exec_start(Loop(), &spec, record_outcome, &outcome, &x), 0);

    taz_exec_cancel(x);

    auto start = std::chrono::steady_clock::now();
    ASSERT_EQ(uv_run(Loop(), UV_RUN_DEFAULT), 0);
    auto elapsed = std::chrono::steady_clock::now() - start;

    EXPECT_TRUE(outcome.called);
    EXPECT_TRUE(outcome.cancelled);
    EXPECT_FALSE(outcome.timed_out);
    EXPECT_LT(elapsed, std::chrono::seconds(10));
}

TEST_F(ExecSpawnTest, TimeoutKillsAsUserGrandchildToo)
{
    std::string reason;
    ScopedHandle token = OwnPrimaryToken(&reason);
    if (!token.valid())
    {
        GTEST_SKIP() << reason;
    }
    const std::string username = OwnEnvVarUtf8(L"USERNAME");
    ASSERT_FALSE(username.empty());
    const std::string system_root = OwnEnvVarUtf8(L"SystemRoot");
    ASSERT_FALSE(system_root.empty());
    const std::string cmd_exe = system_root + "\\System32\\cmd.exe";
    const std::string asan_dir = LoadedAsanRuntimeDirUtf8();
    taz_v1_KeyValue env[1];

    // cmd.exe waits for its own child before it exits, so if on_done fires
    // quickly rather than after the sleeper's full 60 s, the job took the
    // whole tree down together - cmd.exe and the sleeper it spawned - not
    // just the immediate child.
    const char *const args[] = {"/c", taz_test_helper("taz_test_sleeper")};
    taz_exec_spec_t spec{};
    spec.file = cmd_exe.c_str();
    spec.args = args;
    spec.args_count = std::size(args);
    spec.max_output_bytes = 1024;
    spec.timeout_ms = 300;
    spec.token = token.release();
    (void)std::snprintf(spec.identity_user, sizeof(spec.identity_user), "%s",
                        username.c_str());
    if (!asan_dir.empty())
    {
        (void)std::snprintf(env[0].key, sizeof(env[0].key), "PATH");
        (void)std::snprintf(env[0].value, sizeof(env[0].value), "%s",
                            asan_dir.c_str());
        spec.env = env;
        spec.env_count = 1;
    }

    ExecOutcome outcome;
    taz_exec_t *x = nullptr;
    ASSERT_EQ(taz_exec_start(Loop(), &spec, record_outcome, &outcome, &x), 0);

    auto start = std::chrono::steady_clock::now();
    ASSERT_EQ(uv_run(Loop(), UV_RUN_DEFAULT), 0);
    auto elapsed = std::chrono::steady_clock::now() - start;

    EXPECT_TRUE(outcome.called);
    EXPECT_TRUE(outcome.timed_out);
    EXPECT_LT(elapsed, std::chrono::seconds(10));
}

// --- output cap on the as-user path -------------------------------------

TEST_F(ExecSpawnTest, OutputCapTruncatesButAsUserChildIsStillReaped)
{
    std::string reason;
    ScopedHandle token = OwnPrimaryToken(&reason);
    if (!token.valid())
    {
        GTEST_SKIP() << reason;
    }
    const std::string username = OwnEnvVarUtf8(L"USERNAME");
    ASSERT_FALSE(username.empty());
    const std::string asan_dir = LoadedAsanRuntimeDirUtf8();
    taz_v1_KeyValue env[1];

    const char *const args[] = {"--gtest_filter=NoSuchSuite.*"};
    taz_exec_spec_t spec{};
    spec.file = Exe().c_str();
    spec.args = args;
    spec.args_count = 1;
    spec.max_output_bytes = 5;
    spec.token = token.release();
    (void)std::snprintf(spec.identity_user, sizeof(spec.identity_user), "%s",
                        username.c_str());
    if (!asan_dir.empty())
    {
        (void)std::snprintf(env[0].key, sizeof(env[0].key), "PATH");
        (void)std::snprintf(env[0].value, sizeof(env[0].value), "%s",
                            asan_dir.c_str());
        spec.env = env;
        spec.env_count = 1;
    }

    ExecOutcome outcome;
    taz_exec_t *x = nullptr;
    ASSERT_EQ(taz_exec_start(Loop(), &spec, record_outcome, &outcome, &x), 0);

    ASSERT_EQ(uv_run(Loop(), UV_RUN_DEFAULT), 0);

    EXPECT_TRUE(outcome.called);
    EXPECT_TRUE(outcome.truncated);
    EXPECT_LE(outcome.out.size() + outcome.err.size(), 5U);
}

// --- handle-count leak oracle for the as-user path ---------------------
//
// GetProcessHandleCount covers every kind of handle this path opens (token,
// profile, process, wait registration, pipe ends) - ASan does not catch any
// of them. Each spawn below duplicates a fresh token of its own, the way a
// real caller gets a fresh logon or duplicate per spawn, rather than
// reusing one handle across the whole batch.

TEST_F(ExecSpawnTest, HandleCountIsStableAcrossAsUserSpawnBatches)
{
    std::string reason;
    {
        const ScopedHandle probe = OwnPrimaryToken(&reason);
        if (!probe.valid())
        {
            GTEST_SKIP() << reason;
        }
    }
    const std::string username = OwnEnvVarUtf8(L"USERNAME");
    ASSERT_FALSE(username.empty());
    const std::string asan_dir = LoadedAsanRuntimeDirUtf8();
    const char *const gtest_args[] = {"--gtest_filter=NoSuchSuite.*"};

    auto spawn_ok = [&](const char *file, uint32_t timeout_ms)
    {
        std::string local_reason;
        ScopedHandle token = OwnPrimaryToken(&local_reason);
        ASSERT_TRUE(token.valid()) << local_reason;

        taz_v1_KeyValue env[1];
        taz_exec_spec_t spec{};
        spec.file = file;
        spec.args = gtest_args;
        spec.args_count = 1;
        spec.max_output_bytes = 1U << 16;
        spec.token = token.release();
        spec.timeout_ms = timeout_ms;
        (void)std::snprintf(spec.identity_user, sizeof(spec.identity_user),
                            "%s", username.c_str());
        if (!asan_dir.empty())
        {
            (void)std::snprintf(env[0].key, sizeof(env[0].key), "PATH");
            (void)std::snprintf(env[0].value, sizeof(env[0].value), "%s",
                                asan_dir.c_str());
            spec.env = env;
            spec.env_count = 1;
        }

        ExecOutcome outcome;
        taz_exec_t *x = nullptr;
        ASSERT_EQ(taz_exec_start(Loop(), &spec, record_outcome, &outcome, &x),
                  0);
        ASSERT_EQ(uv_run(Loop(), UV_RUN_DEFAULT), 0);
        EXPECT_TRUE(outcome.called);
    };

    auto spawn_fails = [&]()
    {
        std::string local_reason;
        ScopedHandle token = OwnPrimaryToken(&local_reason);
        ASSERT_TRUE(token.valid()) << local_reason;
        const std::string missing = Exe() + "-taz-test-does-not-exist";

        taz_exec_spec_t spec{};
        spec.file = missing.c_str();
        spec.max_output_bytes = 1024;
        spec.token = token.release();
        (void)std::snprintf(spec.identity_user, sizeof(spec.identity_user),
                            "%s", username.c_str());

        ExecOutcome outcome;
        taz_exec_t *x = nullptr;
        EXPECT_EQ(taz_exec_start(Loop(), &spec, record_outcome, &outcome, &x),
                  UV_ENOENT);
        EXPECT_FALSE(outcome.called);
        ASSERT_EQ(uv_run(Loop(), UV_RUN_DEFAULT), 0);
    };

    // Warm-up: the first-ever LoadUserProfileW/DuplicateTokenEx/module-load
    // path in this process can allocate one-time state, so the baseline is
    // measured only once that has already happened once.
    spawn_ok(Exe().c_str(), 0U);

    DWORD baseline = 0;
    ASSERT_TRUE(GetProcessHandleCount(GetCurrentProcess(), &baseline));

    for (int i = 0; i < 10; i++)
    {
        spawn_ok(Exe().c_str(), 0U);
    }
    for (int i = 0; i < 3; i++)
    {
        spawn_fails();
    }
    for (int i = 0; i < 3; i++)
    {
        spawn_ok(taz_test_helper("taz_test_sleeper"), 300U);
    }

    DWORD after = 0;
    ASSERT_TRUE(GetProcessHandleCount(GetCurrentProcess(), &after));
    // Printed unconditionally (not only on failure) so a win-gate run always
    // leaves the actual counts in the log for the task's evidence trail.
    std::cerr << "HandleCountIsStableAcrossAsUserSpawnBatches: baseline="
              << baseline << " after=" << after << '\n';
    EXPECT_EQ(after, baseline);
}
#else
TEST_F(ExecSpawnTest, NonNullTokenReturnsNotSupported)
{
    taz_exec_spec_t spec{};
    spec.file = Exe().c_str();
    spec.token = reinterpret_cast<void *>(1);
    spec.max_output_bytes = 1024;

    ExecOutcome outcome;
    taz_exec_t *x = nullptr;
    EXPECT_EQ(taz_exec_start(Loop(), &spec, record_outcome, &outcome, &x),
              UV_ENOTSUP);
    EXPECT_FALSE(outcome.called);
    EXPECT_EQ(x, nullptr);
}
#endif

// --- env merge --------------------------------------------------------
//
// spec.env entries always include a TAZ_TEST_ECHO_ENV_VAR entry naming the
// variable the child should echo back on stdout (see EchoEnvOnStartup
// above), so these tests observe the merged child environment without
// depending on any external echo/printenv binary.

TEST_F(ExecSpawnTest, ExtraVarIsAddedToChildEnv)
{
    taz_v1_KeyValue env[] = {
        {"TAZ_TEST_ECHO_ENV_VAR", "TAZ_TEST_ADDED_VAR"},
        {"TAZ_TEST_ADDED_VAR", "added_value"},
    };
    taz_exec_spec_t spec{};
    spec.file = Exe().c_str();
    spec.env = env;
    spec.env_count = 2;
    spec.max_output_bytes = 1024;

    ExecOutcome outcome;
    taz_exec_t *x = nullptr;
    ASSERT_EQ(taz_exec_start(Loop(), &spec, record_outcome, &outcome, &x), 0);

    ASSERT_EQ(uv_run(Loop(), UV_RUN_DEFAULT), 0);

    EXPECT_TRUE(outcome.called);
    EXPECT_EQ(outcome.out, "added_value");
}

TEST_F(ExecSpawnTest, ExtraVarOverridesSameNameEntry)
{
    set_parent_env("TAZ_TEST_OVERRIDE_VAR", "original_value");

    taz_v1_KeyValue env[] = {
        {"TAZ_TEST_ECHO_ENV_VAR", "TAZ_TEST_OVERRIDE_VAR"},
        {"TAZ_TEST_OVERRIDE_VAR", "overridden_value"},
    };
    taz_exec_spec_t spec{};
    spec.file = Exe().c_str();
    spec.env = env;
    spec.env_count = 2;
    spec.max_output_bytes = 1024;

    ExecOutcome outcome;
    taz_exec_t *x = nullptr;
    ASSERT_EQ(taz_exec_start(Loop(), &spec, record_outcome, &outcome, &x), 0);

    ASSERT_EQ(uv_run(Loop(), UV_RUN_DEFAULT), 0);

    unset_parent_env("TAZ_TEST_OVERRIDE_VAR");

    EXPECT_TRUE(outcome.called);
    EXPECT_EQ(outcome.out, "overridden_value");
}

#ifndef _WIN32
// POSIX env names are case-sensitive (unlike Windows, where this same
// request would be an override), so a differently-cased extra entry
// must be added alongside the original rather than replacing it.
TEST_F(ExecSpawnTest, DifferentlyCasedNameIsNotTreatedAsOverrideOnPosix)
{
    set_parent_env("TAZ_TEST_CASE_VAR", "original_value");

    taz_v1_KeyValue env[] = {
        {"TAZ_TEST_ECHO_ENV_VAR", "TAZ_TEST_CASE_VAR"},
        {"taz_test_case_var", "should_not_override"},
    };
    taz_exec_spec_t spec{};
    spec.file = Exe().c_str();
    spec.env = env;
    spec.env_count = 2;
    spec.max_output_bytes = 1024;

    ExecOutcome outcome;
    taz_exec_t *x = nullptr;
    ASSERT_EQ(taz_exec_start(Loop(), &spec, record_outcome, &outcome, &x), 0);

    ASSERT_EQ(uv_run(Loop(), UV_RUN_DEFAULT), 0);

    unset_parent_env("TAZ_TEST_CASE_VAR");

    EXPECT_TRUE(outcome.called);
    EXPECT_EQ(outcome.out, "original_value");
}
#endif

TEST_F(ExecSpawnTest, UnrelatedDaemonEnvVarsSurviveUnchanged)
{
    const char *path_value = std::getenv("PATH");
    ASSERT_NE(path_value, nullptr);

    taz_v1_KeyValue env[] = {
        {"TAZ_TEST_ECHO_ENV_VAR", "PATH"},
    };
    taz_exec_spec_t spec{};
    spec.file = Exe().c_str();
    spec.env = env;
    spec.env_count = 1;
    spec.max_output_bytes = 1U << 20;

    ExecOutcome outcome;
    taz_exec_t *x = nullptr;
    ASSERT_EQ(taz_exec_start(Loop(), &spec, record_outcome, &outcome, &x), 0);

    ASSERT_EQ(uv_run(Loop(), UV_RUN_DEFAULT), 0);

    EXPECT_TRUE(outcome.called);
    EXPECT_EQ(outcome.out, path_value);
}

// --- timeout / tree kill / cancel -----------------------------------------
//
// taz_test_sleeper (built from sleeper.c) sleeps for 60 s with no shell
// involved, so these tests have a child that would still be running long
// after the assertions below if the kill path were broken.

TEST_F(ExecSpawnTest, TimeoutKillsChildAndSetsTimedOut)
{
    taz_exec_spec_t spec{};
    spec.file = taz_test_helper("taz_test_sleeper");
    spec.max_output_bytes = 1024;
    spec.timeout_ms = 200;

    ExecOutcome outcome;
    taz_exec_t *x = nullptr;
    ASSERT_EQ(taz_exec_start(Loop(), &spec, record_outcome, &outcome, &x), 0);

    auto start = std::chrono::steady_clock::now();
    ASSERT_EQ(uv_run(Loop(), UV_RUN_DEFAULT), 0);
    auto elapsed = std::chrono::steady_clock::now() - start;

    EXPECT_TRUE(outcome.called);
    EXPECT_TRUE(outcome.timed_out);
    EXPECT_FALSE(outcome.cancelled);
    EXPECT_LT(elapsed, std::chrono::seconds(10));
}

TEST_F(ExecSpawnTest, CancelKillsChildAndSetsCancelled)
{
    taz_exec_spec_t spec{};
    spec.file = taz_test_helper("taz_test_sleeper");
    spec.max_output_bytes = 1024;

    ExecOutcome outcome;
    taz_exec_t *x = nullptr;
    ASSERT_EQ(taz_exec_start(Loop(), &spec, record_outcome, &outcome, &x), 0);

    taz_exec_cancel(x);

    auto start = std::chrono::steady_clock::now();
    ASSERT_EQ(uv_run(Loop(), UV_RUN_DEFAULT), 0);
    auto elapsed = std::chrono::steady_clock::now() - start;

    EXPECT_TRUE(outcome.called);
    EXPECT_TRUE(outcome.cancelled);
    EXPECT_FALSE(outcome.timed_out);
    EXPECT_LT(elapsed, std::chrono::seconds(10));
}

TEST_F(ExecSpawnTest, ZeroTimeoutMeansChildRunsToNormalCompletion)
{
    const char *const args[] = {"--gtest_filter=NoSuchSuite.*"};
    taz_exec_spec_t spec{};
    spec.file = Exe().c_str();
    spec.args = args;
    spec.args_count = 1;
    spec.max_output_bytes = 1U << 20;
    spec.timeout_ms = 0;

    ExecOutcome outcome;
    taz_exec_t *x = nullptr;
    ASSERT_EQ(taz_exec_start(Loop(), &spec, record_outcome, &outcome, &x), 0);

    ASSERT_EQ(uv_run(Loop(), UV_RUN_DEFAULT), 0);

    EXPECT_TRUE(outcome.called);
    EXPECT_EQ(outcome.exit_status, 0);
    EXPECT_FALSE(outcome.timed_out);
}

// --- tree kill, end to end -------------------------------------------------
//
// taz_test_treeparent spawns the sleeper as a grandchild that shares its
// stdout pipe and records the grandchild's pid in a file. Cancelling the exec
// must take the grandchild down too, not just the direct child: on_done only
// fires once the pipe drains, so it also cannot fire early.

std::string tree_pid_file()
{
    const auto *info = ::testing::UnitTest::GetInstance()->current_test_info();
    return ::testing::TempDir() + "taz_tree_" + info->name() + "_" +
           std::to_string(uv_os_getpid()) + ".pid";
}

// Waits (without running the loop) for the helper's complete pid line.
int wait_for_grandchild_pid(const std::string &path)
{
    for (int i = 0; i < 500; i++)
    {
        FILE *f = std::fopen(path.c_str(), "r");
        if (f != nullptr)
        {
            char buf[32] = {0};
            const size_t n = std::fread(buf, 1, sizeof(buf) - 1, f);
            (void)std::fclose(f);
            if (n > 0 && buf[n - 1] == '\n')
            {
                return static_cast<int>(std::strtol(buf, nullptr, 10));
            }
        }
        std::this_thread::sleep_for(std::chrono::milliseconds(20));
    }
    return 0;
}

// A killed grandchild is reparented and may linger as an unreaped zombie,
// which kill(pid, 0) still reports as present. Only Linux exposes the state.
bool process_is_zombie(int pid)
{
#ifdef __linux__
    const std::string path = "/proc/" + std::to_string(pid) + "/stat";
    FILE *f = std::fopen(path.c_str(), "r");
    if (f == nullptr)
    {
        return true;
    }
    char buf[256] = {0};
    const size_t n = std::fread(buf, 1, sizeof(buf) - 1, f);
    (void)std::fclose(f);
    const char *paren = n > 0 ? std::strrchr(buf, ')') : nullptr;
    return paren != nullptr && paren[1] == ' ' && paren[2] == 'Z';
#else
    (void)pid;
    return false;
#endif
}

bool process_alive(int pid)
{
    return uv_kill(pid, 0) == 0 && !process_is_zombie(pid);
}

// Polls briefly: the kill is already delivered when on_done fires, but the
// kernel may take a moment to finish tearing the process down.
bool process_gone_soon(int pid)
{
    for (int i = 0; i < 250; i++)
    {
        if (!process_alive(pid))
        {
            return true;
        }
        std::this_thread::sleep_for(std::chrono::milliseconds(20));
    }
    return false;
}

void expect_tree_dies_on_cancel(uv_loop_t *loop)
{
    const std::string pid_file = tree_pid_file();
    (void)std::remove(pid_file.c_str());
    const char *const args[] = {taz_test_helper("taz_test_sleeper"),
                                pid_file.c_str()};
    taz_exec_spec_t spec{};
    spec.file = taz_test_helper("taz_test_treeparent");
    spec.args = args;
    spec.args_count = 2;
    spec.max_output_bytes = 1024;

    ExecOutcome outcome;
    taz_exec_t *x = nullptr;
    ASSERT_EQ(taz_exec_start(loop, &spec, record_outcome, &outcome, &x), 0);

    const int grandchild = wait_for_grandchild_pid(pid_file);
    ASSERT_GT(grandchild, 0);
    ASSERT_TRUE(process_alive(grandchild)) << "grandchild should be running";

    taz_exec_cancel(x);
    auto start = std::chrono::steady_clock::now();
    ASSERT_EQ(uv_run(loop, UV_RUN_DEFAULT), 0);
    auto elapsed = std::chrono::steady_clock::now() - start;

    EXPECT_TRUE(outcome.called);
    EXPECT_TRUE(outcome.cancelled);
    EXPECT_LT(elapsed, std::chrono::seconds(10));
    EXPECT_TRUE(process_gone_soon(grandchild))
        << "grandchild survived the cancel";
    (void)std::remove(pid_file.c_str());
}

TEST_F(ExecSpawnTest, CancelKillsGrandchildToo)
{
    expect_tree_dies_on_cancel(Loop());
}

#ifdef _WIN32
TEST_F(ExecSpawnTest, ForcedPreWin8ChildRunsToCompletionAndReturnsOutput)
{
    taz_exec_set_pre_win8_for_tests(1);

    const char *const args[] = {"--gtest_filter=NoSuchSuite.*"};
    taz_exec_spec_t spec{};
    spec.file = Exe().c_str();
    spec.args = args;
    spec.args_count = 1;
    spec.max_output_bytes = 1U << 20;

    ExecOutcome outcome;
    taz_exec_t *x = nullptr;
    ASSERT_EQ(taz_exec_start(Loop(), &spec, record_outcome, &outcome, &x), 0);
    ASSERT_EQ(uv_run(Loop(), UV_RUN_DEFAULT), 0);

    EXPECT_TRUE(outcome.called);
    EXPECT_EQ(outcome.exit_status, 0);
    EXPECT_FALSE(outcome.out.empty());
    EXPECT_FALSE(outcome.cancelled);
    EXPECT_FALSE(outcome.timed_out);
}

TEST_F(ExecSpawnTest, ForcedPreWin8CancelKillsGrandchildToo)
{
    taz_exec_set_pre_win8_for_tests(1);
    expect_tree_dies_on_cancel(Loop());
}

TEST_F(ExecSpawnTest, ForcedWin8PlusChildRunsToCompletionAndReturnsOutput)
{
    taz_exec_set_pre_win8_for_tests(0);

    const char *const args[] = {"--gtest_filter=NoSuchSuite.*"};
    taz_exec_spec_t spec{};
    spec.file = Exe().c_str();
    spec.args = args;
    spec.args_count = 1;
    spec.max_output_bytes = 1U << 20;

    ExecOutcome outcome;
    taz_exec_t *x = nullptr;
    ASSERT_EQ(taz_exec_start(Loop(), &spec, record_outcome, &outcome, &x), 0);
    ASSERT_EQ(uv_run(Loop(), UV_RUN_DEFAULT), 0);

    EXPECT_TRUE(outcome.called);
    EXPECT_EQ(outcome.exit_status, 0);
    EXPECT_FALSE(outcome.out.empty());
}
#endif

// --- taz_exec_pid / taz_exec_signal ----------------------------------------
//
// taz_test_sleeper (see above) gives these a live child to probe without
// racing a fast exit; each test cancels it afterward so no sleeper outlives
// its test.

TEST_F(ExecSpawnTest, PidIsNonzeroAfterSpawnAndMatchesTheRealProcess)
{
    taz_exec_spec_t spec{};
    spec.file = taz_test_helper("taz_test_sleeper");
    spec.max_output_bytes = 1024;

    ExecOutcome outcome;
    taz_exec_t *x = nullptr;
    ASSERT_EQ(taz_exec_start(Loop(), &spec, record_outcome, &outcome, &x), 0);

    const uint32_t pid = taz_exec_pid(x);
    EXPECT_GT(pid, 0U);
    // uv_kill with signum 0 is a pure existence check on every platform
    // (POSIX kill(pid, 0); Windows GetExitCodeProcess), never a terminate.
    EXPECT_EQ(uv_kill(static_cast<int>(pid), 0), 0);

    taz_exec_cancel(x);
    ASSERT_EQ(uv_run(Loop(), UV_RUN_DEFAULT), 0);

    EXPECT_TRUE(outcome.called);
    EXPECT_TRUE(outcome.cancelled);
}

// Probes taz_exec_pid/taz_exec_signal from inside the on_done callback
// itself, where x->done is already true but x has not yet been freed (that
// only happens once close_all's handles finish closing, after on_done
// returns) - the one place a test can safely observe the "already finished"
// guard on a still-valid handle.
struct DuringDoneProbe
{
    taz_exec_t *x = nullptr;
    bool called = false;
    uint32_t pid_during_done = 0xFFFFFFFFU;
    int signal_rc_during_done = -1;
};

void probe_during_done(const taz_exec_result_t *result, void *arg)
{
    (void)result;
    auto *probe = static_cast<DuringDoneProbe *>(arg);
    probe->called = true;
    probe->pid_during_done = taz_exec_pid(probe->x);
    probe->signal_rc_during_done = taz_exec_signal(probe->x, 15);
}

TEST_F(ExecSpawnTest, PidAndSignalAreSafeNoOpsOnceOnDoneHasFired)
{
    const char *const args[] = {"--gtest_filter=NoSuchSuite.*"};
    taz_exec_spec_t spec{};
    spec.file = Exe().c_str();
    spec.args = args;
    spec.args_count = 1;
    spec.max_output_bytes = 1U << 20;

    DuringDoneProbe probe;
    taz_exec_t *x = nullptr;
    ASSERT_EQ(taz_exec_start(Loop(), &spec, probe_during_done, &probe, &x), 0);
    probe.x = x;

    ASSERT_EQ(uv_run(Loop(), UV_RUN_DEFAULT), 0);

    EXPECT_TRUE(probe.called);
    EXPECT_EQ(probe.pid_during_done, 0U);
    EXPECT_EQ(probe.signal_rc_during_done, 0);
}

// --- taz_exec_set_on_exit --------------------------------------------------
//
// taz_test_grandchild (see grandchild.c) forks a grandchild that inherits
// stdout and briefly outlives it: the immediate child (the exec's own
// process) exits almost instantly, while its stdout pipe stays open - and
// EOF-less - until the grandchild exits later. This separates "the on-exit
// hook fires" (at the immediate child's own exit) from "on_done fires" (once
// the pipe finally drains), which is exactly the ordering the hook exists to
// prove. The test asserts that ordering directly (a sequence of event
// names), not via wall-clock deltas, so it stays robust under ASan/TSan/
// Valgrind slowdowns.

struct OnExitOrderProbe
{
    std::vector<std::string> order;
    int on_exit_calls = 0;
    uint32_t pid = 0;
    uint64_t start_time = 0;
};

void record_on_exit_order(uint32_t pid, uint64_t start_time,
                          int64_t exit_status, int term_signal, void *arg)
{
    (void)exit_status;
    (void)term_signal;
    auto *probe = static_cast<OnExitOrderProbe *>(arg);

    probe->on_exit_calls++;
    probe->pid = pid;
    probe->start_time = start_time;
    probe->order.emplace_back("on_exit");
}

void record_on_done_order(const taz_exec_result_t *result, void *arg)
{
    (void)result;
    auto *probe = static_cast<OnExitOrderProbe *>(arg);

    probe->order.emplace_back("on_done");
}

#ifndef _WIN32
TEST_F(ExecSpawnTest, OnExitHookFiresBeforeOnDoneWhenGrandchildHoldsStdout)
{
    taz_exec_spec_t spec{};
    spec.file = taz_test_helper("taz_test_grandchild");
    spec.max_output_bytes = 1024;

    OnExitOrderProbe probe;
    taz_exec_t *x = nullptr;
    ASSERT_EQ(taz_exec_start(Loop(), &spec, record_on_done_order, &probe, &x),
              0);
    taz_exec_set_on_exit(x, record_on_exit_order, &probe);
    const uint32_t pid = taz_exec_pid(x);

    ASSERT_EQ(uv_run(Loop(), UV_RUN_DEFAULT), 0);

    ASSERT_EQ(probe.on_exit_calls, 1);
    ASSERT_EQ(probe.order.size(), 2U);
    EXPECT_EQ(probe.order[0], "on_exit");
    EXPECT_EQ(probe.order[1], "on_done");
    EXPECT_EQ(probe.pid, pid);
    EXPECT_GT(probe.start_time, 0U);
}
#else
// taz_test_grandchild compiles as a no-op on Windows (see grandchild.c), so
// the ordering half of the POSIX row above cannot be reproduced here; this
// row instead proves the hook itself works on the as-user path: it fires
// once, with the real pid and a non-zero start key.
TEST_F(ExecSpawnTest, OnExitHookFiresWithRealPidAndStartKeyOnAsUserPath)
{
    std::string reason;
    ScopedHandle token = OwnPrimaryToken(&reason);
    if (!token.valid())
    {
        GTEST_SKIP() << reason;
    }
    const std::string username = OwnEnvVarUtf8(L"USERNAME");
    ASSERT_FALSE(username.empty());
    const std::string asan_dir = LoadedAsanRuntimeDirUtf8();
    taz_v1_KeyValue env[1];

    const char *const args[] = {"--gtest_filter=NoSuchSuite.*"};
    taz_exec_spec_t spec{};
    spec.file = Exe().c_str();
    spec.args = args;
    spec.args_count = 1;
    spec.max_output_bytes = 1U << 20;
    spec.token = token.release();
    (void)std::snprintf(spec.identity_user, sizeof(spec.identity_user), "%s",
                        username.c_str());
    if (!asan_dir.empty())
    {
        (void)std::snprintf(env[0].key, sizeof(env[0].key), "PATH");
        (void)std::snprintf(env[0].value, sizeof(env[0].value), "%s",
                            asan_dir.c_str());
        spec.env = env;
        spec.env_count = 1;
    }

    OnExitOrderProbe probe;
    taz_exec_t *x = nullptr;
    ASSERT_EQ(taz_exec_start(Loop(), &spec, record_on_done_order, &probe, &x),
              0);
    taz_exec_set_on_exit(x, record_on_exit_order, &probe);
    const uint32_t pid = taz_exec_pid(x);

    ASSERT_EQ(uv_run(Loop(), UV_RUN_DEFAULT), 0);

    ASSERT_EQ(probe.on_exit_calls, 1);
    ASSERT_EQ(probe.order.size(), 2U);
    EXPECT_EQ(probe.order[0], "on_exit");
    EXPECT_EQ(probe.order[1], "on_done");
    EXPECT_EQ(probe.pid, pid);
    EXPECT_GT(probe.start_time, 0U);
}
#endif

// Probes taz_exec_set_on_exit from inside the on_done callback itself,
// where x->done is already true but x has not yet been freed (that only
// happens once close_all's handles finish closing, after on_done returns) -
// the same safe-to-observe window PidAndSignalAreSafeNoOpsOnceOnDoneHasFired
// above uses for taz_exec_pid/taz_exec_signal. x must never be touched after
// uv_run returns: by then on_done's close_all has already freed it.
struct SetOnExitDuringDoneProbe
{
    taz_exec_t *x = nullptr;
    OnExitOrderProbe *hook_probe = nullptr;
    bool called = false;
};

void probe_set_on_exit_during_done(const taz_exec_result_t *result, void *arg)
{
    (void)result;
    auto *probe = static_cast<SetOnExitDuringDoneProbe *>(arg);

    probe->called = true;
    taz_exec_set_on_exit(probe->x, record_on_exit_order, probe->hook_probe);
}

TEST_F(ExecSpawnTest, OnExitHookCannotBeArmedFromInsideOnDone)
{
    const char *const args[] = {"--gtest_filter=NoSuchSuite.*"};
    taz_exec_spec_t spec{};
    spec.file = Exe().c_str();
    spec.args = args;
    spec.args_count = 1;
    spec.max_output_bytes = 1U << 20;

    OnExitOrderProbe hook_probe;
    SetOnExitDuringDoneProbe probe;
    taz_exec_t *x = nullptr;
    ASSERT_EQ(taz_exec_start(Loop(), &spec, probe_set_on_exit_during_done,
                             &probe, &x),
              0);
    probe.x = x;
    probe.hook_probe = &hook_probe;

    ASSERT_EQ(uv_run(Loop(), UV_RUN_DEFAULT), 0);

    EXPECT_TRUE(probe.called);
    // on_done had already set x->done by the time it ran, so the hook never
    // got armed - there is no future exit event left to fire it from.
    EXPECT_EQ(hook_probe.on_exit_calls, 0);
}

#ifndef _WIN32
TEST_F(ExecSpawnTest, SignalReachesTheChildsProcessGroupOnPosix)
{
    taz_exec_spec_t spec{};
    spec.file = taz_test_helper("taz_test_sleeper");
    spec.max_output_bytes = 1024;

    ExecOutcome outcome;
    taz_exec_t *x = nullptr;
    ASSERT_EQ(taz_exec_start(Loop(), &spec, record_outcome, &outcome, &x), 0);

    EXPECT_EQ(taz_exec_signal(x, SIGTERM), 0);

    auto start = std::chrono::steady_clock::now();
    ASSERT_EQ(uv_run(Loop(), UV_RUN_DEFAULT), 0);
    auto elapsed = std::chrono::steady_clock::now() - start;

    EXPECT_TRUE(outcome.called);
    EXPECT_EQ(outcome.term_signal, SIGTERM);
    EXPECT_FALSE(outcome.cancelled);
    EXPECT_FALSE(outcome.timed_out);
    EXPECT_LT(elapsed, std::chrono::seconds(10));
}
#else
TEST_F(ExecSpawnTest, SignalIgnoresSignumAndTerminatesTheJobOnWindows)
{
    taz_exec_spec_t spec{};
    spec.file = taz_test_helper("taz_test_sleeper");
    spec.max_output_bytes = 1024;

    ExecOutcome outcome;
    taz_exec_t *x = nullptr;
    ASSERT_EQ(taz_exec_start(Loop(), &spec, record_outcome, &outcome, &x), 0);

    // The null signal delivers nothing, as on POSIX: the job keeps running.
    EXPECT_EQ(taz_exec_signal(x, 0), 0);
    std::this_thread::sleep_for(std::chrono::milliseconds(200));
    (void)uv_run(Loop(), UV_RUN_NOWAIT);
    EXPECT_FALSE(outcome.called);

    EXPECT_EQ(taz_exec_signal(x, SIGTERM), 0);

    auto start = std::chrono::steady_clock::now();
    ASSERT_EQ(uv_run(Loop(), UV_RUN_DEFAULT), 0);
    auto elapsed = std::chrono::steady_clock::now() - start;

    EXPECT_TRUE(outcome.called);
    EXPECT_FALSE(outcome.cancelled);
    EXPECT_FALSE(outcome.timed_out);
    EXPECT_LT(elapsed, std::chrono::seconds(10));
}

TEST_F(ExecSpawnTest, OutOfRangeSignumIsEinvalAndLeavesJobIntactOnWindows)
{
    taz_exec_spec_t spec{};
    spec.file = taz_test_helper("taz_test_sleeper");
    spec.max_output_bytes = 1024;

    ExecOutcome outcome;
    taz_exec_t *x = nullptr;
    ASSERT_EQ(taz_exec_start(Loop(), &spec, record_outcome, &outcome, &x), 0);

    EXPECT_EQ(taz_exec_signal(x, 99999), UV_EINVAL);

    taz_exec_cancel(x);
    ASSERT_EQ(uv_run(Loop(), UV_RUN_DEFAULT), 0);

    EXPECT_TRUE(outcome.called);
    EXPECT_TRUE(outcome.cancelled);
}
#endif

TEST_F(ExecSpawnTest, OutOfRangeSignumDoesNotCrashAndLeavesChildSignalable)
{
    taz_exec_spec_t spec{};
    spec.file = taz_test_helper("taz_test_sleeper");
    spec.max_output_bytes = 1024;

    ExecOutcome outcome;
    taz_exec_t *x = nullptr;
    ASSERT_EQ(taz_exec_start(Loop(), &spec, record_outcome, &outcome, &x), 0);

    (void)taz_exec_signal(x, 99999);

    taz_exec_cancel(x);
    ASSERT_EQ(uv_run(Loop(), UV_RUN_DEFAULT), 0);

    EXPECT_TRUE(outcome.called);
    EXPECT_TRUE(outcome.cancelled);
}

#ifdef _WIN32
class ExecWin32SeamTest : public ::testing::Test
{
  protected:
    void TearDown() override
    {
        taz_exec_set_pre_win8_for_tests(-1);
    }
};

TEST_F(ExecWin32SeamTest, ForcedPreWin8AddsDetachedToTheSpawnFlags)
{
    taz_exec_set_pre_win8_for_tests(1);
    EXPECT_TRUE(taz_exec_win32_is_pre_win8());
    const unsigned int flags = taz_exec_win32_spawn_flags();
    EXPECT_NE(flags & UV_PROCESS_DETACHED, 0U);
    EXPECT_NE(flags & UV_PROCESS_WINDOWS_HIDE, 0U);
}

TEST_F(ExecWin32SeamTest, ForcedWin8PlusLeavesDetachedOut)
{
    taz_exec_set_pre_win8_for_tests(0);
    EXPECT_FALSE(taz_exec_win32_is_pre_win8());
    const unsigned int flags = taz_exec_win32_spawn_flags();
    EXPECT_EQ(flags & UV_PROCESS_DETACHED, 0U);
    EXPECT_NE(flags & UV_PROCESS_WINDOWS_HIDE, 0U);
}

TEST_F(ExecWin32SeamTest, ClearedOverrideFollowsTheRealVersionCheck)
{
    taz_exec_set_pre_win8_for_tests(-1);
    const bool pre = taz_exec_win32_is_pre_win8();
    const unsigned int flags = taz_exec_win32_spawn_flags();
    EXPECT_EQ((flags & UV_PROCESS_DETACHED) != 0U, pre);
    EXPECT_NE(flags & UV_PROCESS_WINDOWS_HIDE, 0U);
    // Independent oracle that holds on any host, including a real pre-Win8
    // boot: without a compat manifest the shim caps the reported version at
    // 6.2, which still answers "8 or newer" correctly.
    // A forced-fallbacks build reports Windows XP instead of the host.
    EXPECT_EQ(pre, taz_win32_fallbacks_forced() || !IsWindows8OrGreater());
}

TEST_F(ExecWin32SeamTest, OverrideIsNotSticky)
{
    taz_exec_set_pre_win8_for_tests(-1);
    const bool real = taz_exec_win32_is_pre_win8();
    taz_exec_set_pre_win8_for_tests(1);
    EXPECT_TRUE(taz_exec_win32_is_pre_win8());
    taz_exec_set_pre_win8_for_tests(-1);
    EXPECT_EQ(taz_exec_win32_is_pre_win8(), real);
}
#endif

} // namespace
