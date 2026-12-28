// Install and uninstall (taz/service_win32.h) against a fake service manager:
// every call that reaches it is recorded and answers from a script, and the
// clock moves only when the code under test sleeps.
#ifdef _WIN32

#include <algorithm>
#include <cstddef>
#include <cstring>
#include <functional>
#include <string>
#include <thread>
#include <vector>

#include <gtest/gtest.h>
#include <uv.h>

#include "taz/daemon.h"
#include "taz/log.h"
#include "taz/platform.h"
#include "taz/service.h"
#include "taz/service_win32.h"
#include "taz/shutdown.h"
#include "taz/win32_compat.h"
#include "taz/work.h"

namespace
{

struct FakeScm
{
    // Script: an error code of 0 means the call succeeds.
    DWORD open_manager_error = 0;
    DWORD create_error = 0;
    DWORD open_service_error = 0;
    DWORD delete_error = 0;
    DWORD description_error = 0;
    DWORD actions_error = 0;
    DWORD flag_error = 0;
    DWORD control_error = 0;
    DWORD query_error = 0;
    size_t query_failures = SIZE_MAX; // how many queries query_error fails
    DWORD register_error = 0;
    DWORD dispatcher_error = 0;
    std::vector<DWORD> start_errors; // one per start; none left: it works
    bool start_always_refused = false;
    DWORD helper_error = 0;
    size_t starts = 0;
    std::wstring helper_exe;
    std::wstring helper_line;
    UINT end_code = 0;
    std::function<void()> on_release;
    // What the status queries answer, in turn; the last one repeats.
    std::vector<DWORD> states{SERVICE_STOPPED};

    // Record.
    std::vector<std::string> calls;
    DWORD manager_access = 0;
    DWORD service_access = 0;
    DWORD type = 0;
    DWORD start = 0;
    DWORD error_control = 0;
    std::wstring name;
    std::wstring display_name;
    std::wstring binary_path;
    std::wstring dependencies;
    std::wstring description;
    bool account_given = false;
    std::vector<SC_ACTION> actions;
    DWORD reset_period = 0;
    BOOL flag_value = FALSE;
    size_t queries = 0;
    DWORD now = 0;
    int open_handles = 0;
    DWORD queried_state = 0;
    std::vector<DWORD> control_states; // the state each control was sent in

    // The service's side: what it reported, in order with its teardown.
    std::vector<std::string> events;
    std::vector<SERVICE_STATUS> reports;
    LPHANDLER_FUNCTION handler = nullptr;
    std::wstring dispatched_name;
    std::function<void(const SERVICE_STATUS &)> on_status;
    std::vector<std::thread> threads;
};

FakeScm *g_fake = nullptr;

int g_manager_token;
int g_service_token;

bool Fails(DWORD error)
{
    if (error != 0)
    {
        SetLastError(error);
        return true;
    }
    return false;
}

SC_HANDLE FakeOpenManager(DWORD access)
{
    g_fake->calls.push_back("open_manager");
    g_fake->manager_access = access;
    if (Fails(g_fake->open_manager_error))
    {
        return nullptr;
    }
    g_fake->open_handles++;
    return reinterpret_cast<SC_HANDLE>(&g_manager_token);
}

SC_HANDLE FakeCreateService(SC_HANDLE manager, const taz_service_create_t *args)
{
    (void)manager;
    g_fake->calls.push_back("create");
    g_fake->name = args->name;
    g_fake->display_name = args->display_name;
    g_fake->service_access = args->access;
    g_fake->type = args->service_type;
    g_fake->start = args->start_type;
    g_fake->error_control = args->error_control;
    g_fake->binary_path = args->binary_path;
    // A list of strings, each with its NUL, ended by an empty one.
    const wchar_t *end = args->dependencies;
    while (*end != L'\0')
    {
        end += wcslen(end) + 1;
    }
    g_fake->dependencies.assign(args->dependencies, end + 1);
    g_fake->account_given = args->account != nullptr;
    if (Fails(g_fake->create_error))
    {
        return nullptr;
    }
    g_fake->open_handles++;
    return reinterpret_cast<SC_HANDLE>(&g_service_token);
}

SC_HANDLE FakeOpenService(SC_HANDLE manager, const wchar_t *name, DWORD access)
{
    (void)manager;
    g_fake->calls.push_back("open_service");
    g_fake->name = name;
    g_fake->service_access = access;
    if (Fails(g_fake->open_service_error))
    {
        return nullptr;
    }
    g_fake->open_handles++;
    return reinterpret_cast<SC_HANDLE>(&g_service_token);
}

BOOL FakeChangeConfig(SC_HANDLE service, DWORD level, void *info)
{
    (void)service;
    g_fake->calls.push_back("config " + std::to_string(level));
    if (level == SERVICE_CONFIG_DESCRIPTION)
    {
        g_fake->description =
            static_cast<SERVICE_DESCRIPTIONW *>(info)->lpDescription;
        return Fails(g_fake->description_error) ? FALSE : TRUE;
    }
    if (level == SERVICE_CONFIG_FAILURE_ACTIONS)
    {
        const auto *failure = static_cast<SERVICE_FAILURE_ACTIONSW *>(info);
        g_fake->actions.assign(failure->lpsaActions,
                               failure->lpsaActions + failure->cActions);
        g_fake->reset_period = failure->dwResetPeriod;
        return Fails(g_fake->actions_error) ? FALSE : TRUE;
    }
    g_fake->flag_value = *static_cast<BOOL *>(info);
    return Fails(g_fake->flag_error) ? FALSE : TRUE;
}

BOOL FakeDeleteService(SC_HANDLE service)
{
    (void)service;
    g_fake->calls.push_back("delete");
    return Fails(g_fake->delete_error) ? FALSE : TRUE;
}

BOOL FakeControlService(SC_HANDLE service, DWORD control,
                        SERVICE_STATUS *status)
{
    (void)service;
    (void)status;
    g_fake->calls.push_back("control " + std::to_string(control));
    g_fake->control_states.push_back(g_fake->queried_state);
    return Fails(g_fake->control_error) ? FALSE : TRUE;
}

BOOL FakeQueryStatus(SC_HANDLE service, SERVICE_STATUS *status)
{
    (void)service;
    const size_t last = g_fake->states.size() - 1;
    const size_t i = g_fake->queries < last ? g_fake->queries : last;
    g_fake->queries++;
    *status = SERVICE_STATUS{};
    if (g_fake->queries <= g_fake->query_failures && Fails(g_fake->query_error))
    {
        return FALSE;
    }
    status->dwCurrentState = g_fake->states[i];
    g_fake->queried_state = status->dwCurrentState;
    return TRUE;
}

BOOL FakeStartService(SC_HANDLE service)
{
    (void)service;
    g_fake->calls.push_back("start");
    const size_t i = g_fake->starts++;
    if (g_fake->start_always_refused)
    {
        SetLastError(ERROR_SERVICE_ALREADY_RUNNING);
        return FALSE;
    }
    const DWORD error =
        i < g_fake->start_errors.size() ? g_fake->start_errors[i] : 0;
    return Fails(error) ? FALSE : TRUE;
}

void FakeCloseHandle(SC_HANDLE handle)
{
    (void)handle;
    g_fake->open_handles--;
}

void FakeSleep(DWORD ms)
{
    g_fake->now += ms;
}

DWORD FakeTick()
{
    return g_fake->now;
}

int g_status_token;

std::string StateName(DWORD state)
{
    switch (state)
    {
        case SERVICE_START_PENDING:
            return "START_PENDING";
        case SERVICE_RUNNING:
            return "RUNNING";
        case SERVICE_STOP_PENDING:
            return "STOP_PENDING";
        case SERVICE_STOPPED:
            return "STOPPED";
        default:
            return std::to_string(state);
    }
}

SERVICE_STATUS_HANDLE FakeRegisterHandler(const wchar_t *name,
                                          LPHANDLER_FUNCTION handler)
{
    g_fake->name = name;
    g_fake->handler = handler;
    if (Fails(g_fake->register_error))
    {
        return nullptr;
    }
    return reinterpret_cast<SERVICE_STATUS_HANDLE>(&g_status_token);
}

BOOL FakeSetStatus(SERVICE_STATUS_HANDLE handle, SERVICE_STATUS *status)
{
    EXPECT_EQ(handle, reinterpret_cast<SERVICE_STATUS_HANDLE>(&g_status_token));
    const SERVICE_STATUS copy = *status;
    g_fake->reports.push_back(copy);
    g_fake->events.push_back(StateName(copy.dwCurrentState));
    if (g_fake->on_status)
    {
        g_fake->on_status(copy);
    }
    return TRUE;
}

BOOL FakeStartDispatcher(const SERVICE_TABLE_ENTRYW *table)
{
    if (Fails(g_fake->dispatcher_error))
    {
        return FALSE;
    }
    g_fake->dispatched_name = table[0].lpServiceName;
    EXPECT_EQ(table[1].lpServiceProc, nullptr);
    table[0].lpServiceProc(0, nullptr);
    return TRUE;
}

BOOL FakeStartHelper(const wchar_t *exe, wchar_t *command_line)
{
    g_fake->events.push_back("helper");
    g_fake->helper_exe = exe;
    g_fake->helper_line = command_line;
    return Fails(g_fake->helper_error) ? FALSE : TRUE;
}

// Recorded instead of ending the test process.
void FakeEndProcess(UINT code)
{
    g_fake->events.push_back("end");
    g_fake->end_code = code;
}

// libuv's process-wide teardown is left out: it may run only once.
void FakeRelease()
{
    g_fake->events.push_back("release");
    if (g_fake->on_release)
    {
        g_fake->on_release();
    }
    taz_platform_flush();
    taz_log_shutdown();
}

const taz_service_scm_t FAKE_SCM = {
    FakeOpenManager,   FakeCreateService,
    FakeOpenService,   FakeChangeConfig,
    FakeDeleteService, FakeControlService,
    FakeQueryStatus,   FakeStartService,
    FakeCloseHandle,   FakeSleep,
    FakeTick,          FakeRegisterHandler,
    FakeSetStatus,     FakeStartDispatcher,
    FakeStartHelper,   FakeRelease,
    FakeEndProcess,
};

bool Called(const FakeScm &scm, const std::string &what)
{
    return std::find(scm.calls.begin(), scm.calls.end(), what) !=
           scm.calls.end();
}

class ServiceWin32 : public testing::Test
{
  protected:
    void SetUp() override
    {
        g_fake = &fake_;
        taz_win32_set_version_for_tests(10, 0);
        taz_service_set_scm_for_tests(&FAKE_SCM);
    }

    void TearDown() override
    {
        taz_service_set_scm_for_tests(nullptr);
        taz_win32_set_version_for_tests(-1, 0);
        g_fake = nullptr;
    }

    FakeScm &Fake()
    {
        return fake_;
    }

    const std::string &Errors() const
    {
        return errors_;
    }

    int Install()
    {
        testing::internal::CaptureStderr();
        const int status = taz_service_install("127.0.0.1", 5555);
        errors_ = testing::internal::GetCapturedStderr();
        return status;
    }

    int Uninstall()
    {
        testing::internal::CaptureStderr();
        const int status = taz_service_uninstall();
        errors_ = testing::internal::GetCapturedStderr();
        return status;
    }

    bool Says(const std::string &part) const
    {
        return errors_.find(part) != std::string::npos;
    }

  private:
    FakeScm fake_;
    std::string errors_;
};

// What the fake records for each level and for the stop request.
constexpr const char *DESCRIPTION_CALL = "config 1";
constexpr const char *ACTIONS_CALL = "config 2";
constexpr const char *FLAG_CALL = "config 4";
constexpr const char *STOP_CALL = "control 1";

TEST_F(ServiceWin32, InstallRegistersAnAutoStartServiceOfLocalSystem)
{
    ASSERT_EQ(Install(), 0) << Errors();
    EXPECT_EQ(Errors(), "");

    EXPECT_EQ(
        Fake().manager_access,
        static_cast<DWORD>(SC_MANAGER_CONNECT | SC_MANAGER_CREATE_SERVICE));
    EXPECT_EQ(Fake().name, L"tazd");
    EXPECT_EQ(Fake().display_name, L"TAZ Test Agent Daemon");
    EXPECT_EQ(Fake().type, static_cast<DWORD>(SERVICE_WIN32_OWN_PROCESS));
    EXPECT_EQ(Fake().start, static_cast<DWORD>(SERVICE_AUTO_START));
    EXPECT_EQ(Fake().error_control, static_cast<DWORD>(SERVICE_ERROR_NORMAL));
    EXPECT_FALSE(Fake().account_given);
    EXPECT_EQ(Fake().dependencies, std::wstring(L"Tcpip\0\0", 7));
    // SERVICE_START is what a restart action needs on the handle.
    EXPECT_EQ(
        Fake().service_access,
        static_cast<DWORD>(SERVICE_CHANGE_CONFIG | SERVICE_START | DELETE));

    // The path this process runs from, quoted, then what the service runs.
    wchar_t self[MAX_PATH];
    ASSERT_NE(GetModuleFileNameW(nullptr, self, MAX_PATH), 0U);
    EXPECT_EQ(Fake().binary_path,
              L"\"" + std::wstring(self) +
                  L"\" --service --host 127.0.0.1 --port 5555");

    EXPECT_FALSE(Called(Fake(), "control " + std::to_string(1)));
    EXPECT_EQ(Fake().open_handles, 0);
}

TEST_F(ServiceWin32, InstallDescribesTheServiceAndItsRestarts)
{
    ASSERT_EQ(Install(), 0) << Errors();

    EXPECT_EQ(Fake().calls, (std::vector<std::string>{
                                "open_manager", "create", DESCRIPTION_CALL,
                                ACTIONS_CALL, FLAG_CALL}));
    EXPECT_FALSE(Fake().description.empty());
    ASSERT_EQ(Fake().actions.size(), 3U);
    const DWORD delays[] = {1000, 5000, 30000};
    for (size_t i = 0; i < Fake().actions.size(); i++)
    {
        EXPECT_EQ(Fake().actions[i].Type, SC_ACTION_RESTART) << i;
        EXPECT_EQ(Fake().actions[i].Delay, delays[i]) << i;
    }
    EXPECT_EQ(Fake().reset_period, 86400U);
    EXPECT_EQ(Fake().flag_value, TRUE);
}

TEST_F(ServiceWin32, InstallBeforeVistaNeverAsksForTheFailureActionsFlag)
{
    taz_win32_set_version_for_tests(5, 1);

    ASSERT_EQ(Install(), 0) << Errors();

    EXPECT_TRUE(Called(Fake(), DESCRIPTION_CALL));
    EXPECT_TRUE(Called(Fake(), ACTIONS_CALL));
    EXPECT_FALSE(Called(Fake(), FLAG_CALL));
}

TEST_F(ServiceWin32, InstallSkipsASettingThisWindowsDoesNotKnow)
{
    DWORD FakeScm::*const levels[] = {&FakeScm::description_error,
                                      &FakeScm::actions_error,
                                      &FakeScm::flag_error};
    for (size_t i = 0; i < 4; i++)
    {
        SCOPED_TRACE(i);
        Fake() = FakeScm{};
        for (size_t level = 0; level < 3; level++)
        {
            // One level alone, then all of them.
            if (i == level || i == 3)
            {
                Fake().*levels[level] = ERROR_INVALID_LEVEL;
            }
        }

        EXPECT_EQ(Install(), 0) << Errors();
        EXPECT_EQ(Errors(), "");
        EXPECT_TRUE(Called(Fake(), FLAG_CALL));
        EXPECT_FALSE(Called(Fake(), "delete"));
        EXPECT_EQ(Fake().open_handles, 0);
    }
}

TEST_F(ServiceWin32, InstallRemovesTheServiceWhenASettingFails)
{
    DWORD FakeScm::*const levels[] = {&FakeScm::description_error,
                                      &FakeScm::actions_error,
                                      &FakeScm::flag_error};
    for (size_t level = 0; level < 3; level++)
    {
        SCOPED_TRACE(level);
        Fake() = FakeScm{};
        Fake().*levels[level] = ERROR_INVALID_PARAMETER;

        EXPECT_EQ(Install(), 1);
        EXPECT_TRUE(Called(Fake(), "delete"));
        EXPECT_TRUE(Says("error: service install: ChangeServiceConfig2W "
                         "failed: Windows error 87\n"))
            << Errors();
        EXPECT_EQ(Fake().open_handles, 0);
    }
}

TEST_F(ServiceWin32, InstallSaysWhenTheHalfMadeServiceCannotBeRemoved)
{
    Fake().description_error = ERROR_INVALID_PARAMETER;
    Fake().delete_error = ERROR_ACCESS_DENIED;

    EXPECT_EQ(Install(), 1);

    EXPECT_TRUE(Says("ChangeServiceConfig2W failed")) << Errors();
    EXPECT_TRUE(Says("DeleteService failed")) << Errors();
}

TEST_F(ServiceWin32, InstallWithoutTheRightsNamesTheElevatedPrompt)
{
    Fake().open_manager_error = ERROR_ACCESS_DENIED;

    EXPECT_EQ(Install(), 1);

    EXPECT_EQ(Errors(), "error: service install: OpenSCManagerW failed: access "
                        "denied, run it from an elevated prompt (Windows error "
                        "5)\n");
    EXPECT_FALSE(Called(Fake(), "create"));
}

TEST_F(ServiceWin32, InstallLeavesAnInstalledServiceAlone)
{
    Fake().create_error = ERROR_SERVICE_EXISTS;

    EXPECT_EQ(Install(), 1);

    EXPECT_EQ(Errors(),
              "error: service install: CreateServiceW failed: already "
              "installed (Windows error 1073)\n");
    EXPECT_EQ(Fake().calls,
              (std::vector<std::string>{"open_manager", "create"}));
    EXPECT_EQ(Fake().open_handles, 0);
}

TEST_F(ServiceWin32, InstallSaysAServiceMarkedForDeletionIsStillThere)
{
    Fake().create_error = ERROR_SERVICE_MARKED_FOR_DELETE;

    EXPECT_EQ(Install(), 1);

    EXPECT_TRUE(Says("marked for deletion")) << Errors();
    EXPECT_TRUE(Says("(Windows error 1072)")) << Errors();
}

TEST_F(ServiceWin32, UninstallDeletesAStoppedServiceAtOnce)
{
    ASSERT_EQ(Uninstall(), 0) << Errors();

    EXPECT_EQ(Errors(), "");
    EXPECT_EQ(Fake().calls, (std::vector<std::string>{
                                "open_manager", "open_service", "delete"}));
    EXPECT_EQ(Fake().name, L"tazd");
    EXPECT_EQ(Fake().service_access,
              static_cast<DWORD>(SERVICE_STOP | SERVICE_QUERY_STATUS | DELETE));
    EXPECT_EQ(Fake().now, 0U);
    EXPECT_EQ(Fake().open_handles, 0);
}

TEST_F(ServiceWin32, UninstallStopsARunningServiceAndWaitsForIt)
{
    Fake().states = {SERVICE_RUNNING, SERVICE_STOP_PENDING,
                     SERVICE_STOP_PENDING, SERVICE_STOPPED};

    ASSERT_EQ(Uninstall(), 0) << Errors();

    EXPECT_EQ(Fake().calls,
              (std::vector<std::string>{"open_manager", "open_service",
                                        STOP_CALL, "delete"}));
    EXPECT_EQ(Fake().queries, 4U);
}

TEST_F(ServiceWin32, UninstallAsksAStartingServiceOnceItRuns)
{
    Fake().states = {SERVICE_START_PENDING, SERVICE_RUNNING, SERVICE_STOPPED};

    ASSERT_EQ(Uninstall(), 0) << Errors();

    EXPECT_EQ(Fake().calls,
              (std::vector<std::string>{"open_manager", "open_service",
                                        STOP_CALL, "delete"}));
    EXPECT_EQ(Fake().control_states, std::vector<DWORD>{SERVICE_RUNNING});
}

TEST_F(ServiceWin32, UninstallNamesAStatusQueryThatKeepsFailing)
{
    Fake().query_error = ERROR_ACCESS_DENIED;

    EXPECT_EQ(Uninstall(), 1);

    EXPECT_TRUE(Called(Fake(), "delete"));
    EXPECT_TRUE(Says("error: service uninstall: QueryServiceStatus failed: "
                     "access denied"))
        << Errors();
    EXPECT_TRUE(Says("did not stop in 30 s")) << Errors();
}

TEST_F(ServiceWin32, UninstallNamesAStopThatIsAlwaysRefused)
{
    Fake().states = {SERVICE_RUNNING};
    Fake().control_error = ERROR_DEPENDENT_SERVICES_RUNNING;

    EXPECT_EQ(Uninstall(), 1);

    EXPECT_TRUE(Says("error: service uninstall: ControlService failed: "
                     "Windows error 1051\n"))
        << Errors();
}

TEST_F(ServiceWin32, UninstallForgetsAFailureThatPassed)
{
    Fake().states = {SERVICE_RUNNING, SERVICE_STOP_PENDING};
    Fake().query_error = ERROR_ACCESS_DENIED;
    Fake().query_failures = 1;

    EXPECT_EQ(Uninstall(), 1);

    EXPECT_FALSE(Says("QueryServiceStatus")) << Errors();
}

TEST_F(ServiceWin32, UninstallAsksAgainAfterARefusedStop)
{
    Fake().states = {SERVICE_RUNNING, SERVICE_RUNNING, SERVICE_STOPPED};
    Fake().control_error = ERROR_SERVICE_CANNOT_ACCEPT_CTRL;

    ASSERT_EQ(Uninstall(), 0) << Errors();

    EXPECT_EQ(Fake().calls,
              (std::vector<std::string>{"open_manager", "open_service",
                                        STOP_CALL, STOP_CALL, "delete"}));
}

TEST_F(ServiceWin32, UninstallDeletesAServiceThatWillNotStopAfterTheBound)
{
    Fake().states = {SERVICE_RUNNING, SERVICE_STOP_PENDING};

    EXPECT_EQ(Uninstall(), 1);

    EXPECT_TRUE(Called(Fake(), "delete"));
    EXPECT_EQ(Fake().now, 30000U);
    EXPECT_EQ(Errors(), "error: service uninstall: the service did not stop in "
                        "30 s; it is marked for deletion and goes when its "
                        "process ends\n");
    EXPECT_EQ(Fake().open_handles, 0);
}

TEST_F(ServiceWin32, UninstallSaysThereIsNoService)
{
    Fake().open_service_error = ERROR_SERVICE_DOES_NOT_EXIST;

    EXPECT_EQ(Uninstall(), 1);

    EXPECT_EQ(Errors(), "error: service uninstall: OpenServiceW failed: not "
                        "installed (Windows error 1060)\n");
    EXPECT_FALSE(Called(Fake(), "delete"));
    EXPECT_EQ(Fake().open_handles, 0);
}

TEST_F(ServiceWin32, UninstallReportsADeleteThatFails)
{
    Fake().delete_error = ERROR_SERVICE_MARKED_FOR_DELETE;

    EXPECT_EQ(Uninstall(), 1);

    EXPECT_TRUE(Says("DeleteService failed: marked for deletion")) << Errors();
    EXPECT_EQ(Fake().open_handles, 0);
}

class ServiceRelaunch : public ServiceWin32
{
  protected:
    int Relaunch()
    {
        testing::internal::CaptureStderr();
        const int status = taz_service_relaunch();
        errors_ = testing::internal::GetCapturedStderr();
        return status;
    }

    bool SaysAtRelaunch(const std::string &part) const
    {
        return errors_.find(part) != std::string::npos;
    }

    const std::string &RelaunchErrors() const
    {
        return errors_;
    }

  private:
    std::string errors_;
};

TEST_F(ServiceRelaunch, AStoppedServiceIsStartedAtOnce)
{
    ASSERT_EQ(Relaunch(), 0) << RelaunchErrors();

    EXPECT_EQ(RelaunchErrors(), "");
    EXPECT_EQ(Fake().calls, (std::vector<std::string>{
                                "open_manager", "open_service", "start"}));
    EXPECT_EQ(Fake().manager_access, static_cast<DWORD>(SC_MANAGER_CONNECT));
    EXPECT_EQ(Fake().service_access,
              static_cast<DWORD>(SERVICE_QUERY_STATUS | SERVICE_START));
    EXPECT_EQ(Fake().name, L"tazd");
    EXPECT_EQ(Fake().now, 0U);
    EXPECT_EQ(Fake().open_handles, 0);
}

TEST_F(ServiceRelaunch, TheStartWaitsUntilTheServiceHasStopped)
{
    Fake().states = {SERVICE_STOP_PENDING, SERVICE_STOP_PENDING,
                     SERVICE_STOPPED};

    ASSERT_EQ(Relaunch(), 0) << RelaunchErrors();

    EXPECT_EQ(Fake().queries, 3U);
    EXPECT_EQ(Fake().starts, 1U);
    EXPECT_EQ(Fake().now, 200U);
}

TEST_F(ServiceRelaunch, AServiceSomeoneElseStartedIsLeftAlone)
{
    for (const DWORD state : {static_cast<DWORD>(SERVICE_START_PENDING),
                              static_cast<DWORD>(SERVICE_RUNNING)})
    {
        Fake() = FakeScm{};
        Fake().states = {SERVICE_STOP_PENDING, state};

        EXPECT_EQ(Relaunch(), 0) << RelaunchErrors();
        EXPECT_EQ(Fake().starts, 0U);
    }
}

// The old process has reported STOPPED but not yet exited.
TEST_F(ServiceRelaunch, AlreadyRunningWhileStoppedIsAskedAgain)
{
    Fake().start_errors = {ERROR_SERVICE_ALREADY_RUNNING};

    ASSERT_EQ(Relaunch(), 0) << RelaunchErrors();

    EXPECT_EQ(Fake().starts, 2U);
    EXPECT_EQ(Fake().open_handles, 0);
}

TEST_F(ServiceRelaunch, AlreadyRunningAndNotStoppedIsSuccess)
{
    Fake().start_errors = {ERROR_SERVICE_ALREADY_RUNNING};
    Fake().states = {SERVICE_STOPPED, SERVICE_RUNNING};

    ASSERT_EQ(Relaunch(), 0) << RelaunchErrors();

    EXPECT_EQ(Fake().starts, 1U);
}

TEST_F(ServiceRelaunch, AlreadyRunningForeverEndsAtTheBound)
{
    Fake().start_always_refused = true;

    EXPECT_EQ(Relaunch(), 1);

    EXPECT_EQ(Fake().now, 30000U);
    EXPECT_TRUE(SaysAtRelaunch("StartServiceW failed")) << RelaunchErrors();
    EXPECT_TRUE(SaysAtRelaunch("(Windows error 1056)") ||
                SaysAtRelaunch("Windows error 1056"))
        << RelaunchErrors();
    EXPECT_EQ(Fake().open_handles, 0);
}

TEST_F(ServiceRelaunch, AnyOtherStartErrorEndsIt)
{
    Fake().start_errors = {ERROR_SERVICE_DISABLED};

    EXPECT_EQ(Relaunch(), 1);

    EXPECT_EQ(Fake().starts, 1U);
    EXPECT_EQ(RelaunchErrors(),
              "error: service relaunch: StartServiceW failed: "
              "Windows error 1058\n");
}

TEST_F(ServiceRelaunch, AServiceThatNeverStopsEndsAtTheBound)
{
    Fake().states = {SERVICE_STOP_PENDING};

    EXPECT_EQ(Relaunch(), 1);

    EXPECT_EQ(Fake().now, 30000U);
    EXPECT_EQ(Fake().starts, 0U);
    EXPECT_TRUE(SaysAtRelaunch("did not stop in 30 s")) << RelaunchErrors();
}

TEST_F(ServiceRelaunch, ACallThatKeepsFailingIsNamed)
{
    Fake().query_error = ERROR_ACCESS_DENIED;

    EXPECT_EQ(Relaunch(), 1);

    EXPECT_TRUE(SaysAtRelaunch("QueryServiceStatus failed: access denied"))
        << RelaunchErrors();

    Fake() = FakeScm{};
    Fake().open_service_error = ERROR_SERVICE_DOES_NOT_EXIST;

    EXPECT_EQ(Relaunch(), 1);

    EXPECT_TRUE(SaysAtRelaunch("OpenServiceW failed: not installed"))
        << RelaunchErrors();
    EXPECT_EQ(Fake().open_handles, 0);
}

// A console table for the fallback: asks for the stop itself.
void ConsoleOpenStopPath(void *context, uv_loop_t *loop)
{
    ++*static_cast<int *>(context);
    taz_platform_init_stop(loop);
    taz_platform_request_stop();
}

void ConsoleRelease(void *context)
{
    (void)context;
    taz_platform_flush();
    taz_log_shutdown();
}

constexpr int CONSOLE_EXIT = 42;

int ConsoleFinished(void *context, int status, char *const *restart_argv)
{
    (void)context;
    (void)restart_argv;
    return status == 0 ? CONSOLE_EXIT : 1;
}

class ServiceRun : public ServiceWin32
{
  protected:
    void SetUp() override
    {
        ServiceWin32::SetUp();
        taz_platform_remove_console_handler_for_tests();
    }

    int Run(int port = 0, const char *host = "127.0.0.1")
    {
        char arg0[] = "tazd";
        char arg1[] = "--service";
        char *const argv[] = {arg0, arg1, nullptr};
        console_ops_.open_stop_path = ConsoleOpenStopPath;
        console_ops_.release = ConsoleRelease;
        console_ops_.finished = ConsoleFinished;
        taz_daemon_config_t config = {};
        config.host = host;
        config.port = port;
        config.argc = 2;
        config.argv = argv;
        config.ops = &console_ops_;
        config.context = &console_runs_;

        testing::internal::CaptureStdout();
        testing::internal::CaptureStderr();
        const int status = taz_service_run(&config);
        (void)testing::internal::GetCapturedStdout();
        errors_ = testing::internal::GetCapturedStderr();
        for (std::thread &thread : Fake().threads)
        {
            thread.join();
        }
        Fake().threads.clear();
        taz_work_reset_for_tests();
        taz_shutdown_reset_for_tests();
        return status;
    }

    // As the service manager does: from a thread of its own.
    void ControlFromAnotherThread(DWORD control)
    {
        Fake().threads.emplace_back(Fake().handler, control);
    }

    bool SaysAtRun(const std::string &part) const
    {
        return errors_.find(part) != std::string::npos;
    }

    const std::string &RunErrors() const
    {
        return errors_;
    }

    int ConsoleRuns() const
    {
        return console_runs_;
    }

  private:
    taz_daemon_ops_t console_ops_ = {};
    int console_runs_ = 0;
    std::string errors_;
};

TEST_F(ServiceRun, AStopControlWalksTheStatusToStoppedLast)
{
    for (const int code : {SERVICE_CONTROL_STOP, SERVICE_CONTROL_SHUTDOWN})
    {
        const DWORD control = static_cast<DWORD>(code);
        SCOPED_TRACE(control);
        Fake() = FakeScm{};
        bool console_handler = true;
        Fake().on_status = [&](const SERVICE_STATUS &status)
        {
            if (status.dwCurrentState == SERVICE_RUNNING)
            {
                console_handler = taz_platform_console_handler_active();
                ControlFromAnotherThread(control);
            }
            // Long enough for the checkpoint timer to come due while the
            // loop still drains.
            if (status.dwCurrentState == SERVICE_STOP_PENDING &&
                status.dwCheckPoint == 2)
            {
                Sleep(700);
            }
        };

        ASSERT_EQ(Run(), 0) << RunErrors();

        EXPECT_EQ(Fake().dispatched_name, L"tazd");
        EXPECT_EQ(Fake().name, L"tazd");
        EXPECT_FALSE(console_handler);
        EXPECT_EQ(Fake().events,
                  (std::vector<std::string>{
                      "START_PENDING", "RUNNING", "STOP_PENDING",
                      "STOP_PENDING", "STOP_PENDING", "release", "STOPPED"}));
        DWORD checkpoint = 0;
        for (const SERVICE_STATUS &status : Fake().reports)
        {
            EXPECT_EQ(status.dwServiceType,
                      static_cast<DWORD>(SERVICE_WIN32_OWN_PROCESS));
            if (status.dwCurrentState == SERVICE_START_PENDING)
            {
                EXPECT_GT(status.dwWaitHint, 0U);
            }
            if (status.dwCurrentState == SERVICE_RUNNING ||
                status.dwCurrentState == SERVICE_STOPPED)
            {
                EXPECT_EQ(status.dwCheckPoint, 0U);
                EXPECT_EQ(status.dwWaitHint, 0U);
            }
            EXPECT_EQ(status.dwWin32ExitCode, static_cast<DWORD>(NO_ERROR));
            EXPECT_EQ(status.dwControlsAccepted,
                      status.dwCurrentState == SERVICE_RUNNING
                          ? static_cast<DWORD>(SERVICE_ACCEPT_STOP |
                                               SERVICE_ACCEPT_SHUTDOWN)
                          : 0U);
            if (status.dwCurrentState == SERVICE_STOP_PENDING)
            {
                EXPECT_GT(status.dwCheckPoint, checkpoint);
                EXPECT_GT(status.dwWaitHint, 0U);
                checkpoint = status.dwCheckPoint;
            }
        }
    }
}

TEST_F(ServiceRun, AControlOutsideRunningDoesNothing)
{
    Fake().on_status = [&](const SERVICE_STATUS &status)
    {
        const size_t count = Fake().reports.size();
        if (status.dwCurrentState == SERVICE_START_PENDING)
        {
            Fake().handler(SERVICE_CONTROL_STOP);
            EXPECT_EQ(Fake().reports.size(), count);
        }
        else if (status.dwCurrentState == SERVICE_RUNNING && count == 2)
        {
            Fake().handler(SERVICE_CONTROL_PAUSE);
            EXPECT_EQ(Fake().reports.size(), count);
            // Reports the current status again.
            Fake().handler(SERVICE_CONTROL_INTERROGATE);
            EXPECT_EQ(Fake().reports.size(), count + 1);
            ControlFromAnotherThread(SERVICE_CONTROL_STOP);
        }
        else if (status.dwCurrentState == SERVICE_STOP_PENDING &&
                 status.dwCheckPoint == 1)
        {
            Fake().handler(SERVICE_CONTROL_STOP);
            EXPECT_EQ(Fake().reports.size(), count);
        }
    };

    ASSERT_EQ(Run(), 0) << RunErrors();

    const size_t count = Fake().reports.size();
    EXPECT_EQ(Fake().events.back(), "STOPPED");
    Fake().handler(SERVICE_CONTROL_STOP);
    Fake().handler(SERVICE_CONTROL_INTERROGATE);
    EXPECT_EQ(Fake().reports.size(), count);
}

TEST_F(ServiceRun, ARestartStaysRunningUntilTheLoopHasReturned)
{
    Fake().on_status = [](const SERVICE_STATUS &status)
    {
        if (status.dwCurrentState == SERVICE_RUNNING)
        {
            // On the loop's own thread.
            taz_shutdown_request(TAZ_SHUTDOWN_RESTART);
        }
    };

    ASSERT_EQ(Run(), 0) << RunErrors();

    EXPECT_EQ(Fake().events,
              (std::vector<std::string>{"START_PENDING", "RUNNING", "release",
                                        "STOP_PENDING", "helper", "STOPPED"}));
    wchar_t self[MAX_PATH];
    ASSERT_NE(GetModuleFileNameW(nullptr, self, MAX_PATH), 0U);
    EXPECT_EQ(Fake().helper_exe, std::wstring(self));
    EXPECT_EQ(Fake().helper_line,
              L"\"" + std::wstring(self) + L"\" service relaunch");
    EXPECT_EQ(Fake().reports.back().dwWin32ExitCode,
              static_cast<DWORD>(NO_ERROR));
}

TEST_F(ServiceRun, AStopWhileARestartDrainsStartsNoHelper)
{
    Fake().on_status = [this](const SERVICE_STATUS &status)
    {
        if (status.dwCurrentState == SERVICE_RUNNING)
        {
            taz_shutdown_request(TAZ_SHUTDOWN_RESTART);
            Fake().handler(SERVICE_CONTROL_STOP);
        }
    };

    ASSERT_EQ(Run(), 0) << RunErrors();

    EXPECT_EQ(std::count(Fake().events.begin(), Fake().events.end(), "helper"),
              0);
    EXPECT_EQ(Fake().events.back(), "STOPPED");
}

// Accepted after the loop's last turn, so no shutdown request ever hears it.
TEST_F(ServiceRun, AStopAfterTheLoopHasReturnedStartsNoHelper)
{
    for (const int code : {SERVICE_CONTROL_STOP, SERVICE_CONTROL_SHUTDOWN})
    {
        const DWORD control = static_cast<DWORD>(code);
        SCOPED_TRACE(control);
        Fake() = FakeScm{};
        Fake().on_status = [](const SERVICE_STATUS &status)
        {
            if (status.dwCurrentState == SERVICE_RUNNING)
            {
                taz_shutdown_request(TAZ_SHUTDOWN_RESTART);
            }
        };
        Fake().on_release = [this, control] { Fake().handler(control); };

        ASSERT_EQ(Run(), 0) << RunErrors();

        EXPECT_EQ(Fake().events, (std::vector<std::string>{
                                     "START_PENDING", "RUNNING", "release",
                                     "STOP_PENDING", "STOPPED"}));
    }
}

// The service manager accepted the stop while the service was still RUNNING,
// and its handler runs just as the verdict is being taken.
TEST_F(ServiceRun, AStopArrivingWithTheVerdictStartsNoHelper)
{
    Fake().on_status = [this](const SERVICE_STATUS &status)
    {
        if (status.dwCurrentState == SERVICE_RUNNING)
        {
            taz_shutdown_request(TAZ_SHUTDOWN_RESTART);
        }
        else if (status.dwCurrentState == SERVICE_STOP_PENDING)
        {
            // Reported under the status lock, which the handler then waits
            // for.
            ControlFromAnotherThread(SERVICE_CONTROL_STOP);
            Sleep(200);
        }
    };

    ASSERT_EQ(Run(), 0) << RunErrors();

    EXPECT_EQ(Fake().events,
              (std::vector<std::string>{"START_PENDING", "RUNNING", "release",
                                        "STOP_PENDING", "STOPPED"}));
}

// Without STOPPED the service manager counts it as a failure on every Windows
// and applies the restart actions.
TEST_F(ServiceRun, AHelperThatCannotStartEndsTheProcessWithoutStopped)
{
    Fake().helper_error = ERROR_ACCESS_DENIED;
    Fake().on_status = [](const SERVICE_STATUS &status)
    {
        if (status.dwCurrentState == SERVICE_RUNNING)
        {
            taz_shutdown_request(TAZ_SHUTDOWN_RESTART);
        }
    };

    EXPECT_EQ(Run(), 1);

    EXPECT_EQ(Fake().events,
              (std::vector<std::string>{"START_PENDING", "RUNNING", "release",
                                        "STOP_PENDING", "helper", "end"}));
    EXPECT_NE(Fake().end_code, 0U);
}

// Left open on the daemon's loop, so that the loop cannot be closed.
void LeaveAHandleOpen(uv_timer_t *timer)
{
    taz_server_t *server = taz_shutdown_bound_server_for_tests();
    ASSERT_NE(server, nullptr);
    ASSERT_EQ(uv_timer_init(&server->loop, timer), 0);
}

// Before Vista a STOPPED with an error code is not restarted, and a helper
// would start a second time what the failure actions already start.
TEST_F(ServiceRun, AnUncleanRestartEndsTheProcessWithoutStopped)
{
    uv_timer_t left_open;
    Fake().on_status = [&](const SERVICE_STATUS &status)
    {
        if (status.dwCurrentState == SERVICE_RUNNING)
        {
            LeaveAHandleOpen(&left_open);
            taz_shutdown_request(TAZ_SHUTDOWN_RESTART);
        }
    };

    EXPECT_EQ(Run(), 1);

    EXPECT_EQ(Fake().events,
              (std::vector<std::string>{"START_PENDING", "RUNNING", "release",
                                        "STOP_PENDING", "end"}));
    EXPECT_NE(Fake().end_code, 0U);
}

// With the Vista flag, an error code on STOPPED would undo the stop.
TEST_F(ServiceRun, AnAskedForStopReportsSuccessEvenWhenUnclean)
{
    for (const bool restarting : {false, true})
    {
        SCOPED_TRACE(restarting);
        Fake() = FakeScm{};
        uv_timer_t left_open;
        Fake().on_status = [&](const SERVICE_STATUS &status)
        {
            if (status.dwCurrentState == SERVICE_RUNNING)
            {
                LeaveAHandleOpen(&left_open);
                if (restarting)
                {
                    taz_shutdown_request(TAZ_SHUTDOWN_RESTART);
                }
                Fake().handler(SERVICE_CONTROL_STOP);
            }
        };

        EXPECT_EQ(Run(), 1);

        ASSERT_FALSE(Fake().reports.empty());
        EXPECT_EQ(Fake().events.back(), "STOPPED");
        EXPECT_EQ(Fake().reports.back().dwWin32ExitCode,
                  static_cast<DWORD>(NO_ERROR));
        EXPECT_EQ(Fake().reports.back().dwServiceSpecificExitCode, 0U);
        EXPECT_EQ(
            std::count(Fake().events.begin(), Fake().events.end(), "helper"),
            0);
    }
}

TEST_F(ServiceWin32, EveryWayOfEndingHasItsExitCodes)
{
    const struct
    {
        int status;
        int listened;
        DWORD win32_exit;
        DWORD specific;
    } rows[] = {
        {0, 1, NO_ERROR, 0},
        {UV_EBUSY, 1, NO_ERROR, 0},
        {UV_EADDRINUSE, 1, NO_ERROR, 0},
        {UV_EADDRINUSE, 0, WSAEADDRINUSE, 0},
        {UV_EADDRNOTAVAIL, 0, WSAEADDRNOTAVAIL, 0},
        {UV_EACCES, 0, WSAEACCES, 0},
        {UV_EINVAL, 0, ERROR_SERVICE_SPECIFIC_ERROR, 1},
    };
    for (const auto &row : rows)
    {
        SCOPED_TRACE(row.status);
        DWORD win32_exit = 99;
        DWORD specific = 99;
        taz_service_exit_codes(row.status, row.listened, &win32_exit,
                               &specific);
        EXPECT_EQ(win32_exit, row.win32_exit);
        EXPECT_EQ(specific, row.specific);
    }
}

TEST_F(ServiceRun, ATakenPortStopsWithTheSocketError)
{
    uv_loop_t loop;
    uv_tcp_t holder;
    struct sockaddr_in addr;
    struct sockaddr_storage bound;
    int length = sizeof(bound);
    ASSERT_EQ(uv_loop_init(&loop), 0);
    ASSERT_EQ(uv_tcp_init(&loop, &holder), 0);
    ASSERT_EQ(uv_ip4_addr("127.0.0.1", 0, &addr), 0);
    ASSERT_EQ(
        uv_tcp_bind(&holder, reinterpret_cast<const sockaddr *>(&addr), 0), 0);
    ASSERT_EQ(uv_listen(reinterpret_cast<uv_stream_t *>(&holder), 1,
                        [](uv_stream_t *, int) {}),
              0);
    ASSERT_EQ(uv_tcp_getsockname(&holder, reinterpret_cast<sockaddr *>(&bound),
                                 &length),
              0);
    const int port =
        ntohs(reinterpret_cast<const sockaddr_in *>(&bound)->sin_port);

    EXPECT_EQ(Run(port), 1);

    EXPECT_EQ(Fake().events, (std::vector<std::string>{"START_PENDING",
                                                       "release", "STOPPED"}));
    EXPECT_EQ(Fake().reports.back().dwWin32ExitCode,
              static_cast<DWORD>(WSAEADDRINUSE));

    uv_close(reinterpret_cast<uv_handle_t *>(&holder), nullptr);
    (void)uv_run(&loop, UV_RUN_DEFAULT);
    EXPECT_EQ(uv_loop_close(&loop), 0);
}

TEST_F(ServiceRun, AnyOtherFailedStartIsAServiceSpecificError)
{
    EXPECT_EQ(Run(0, "nonsense"), 1);

    ASSERT_FALSE(Fake().reports.empty());
    EXPECT_EQ(Fake().events.back(), "STOPPED");
    EXPECT_EQ(Fake().reports.back().dwWin32ExitCode,
              static_cast<DWORD>(ERROR_SERVICE_SPECIFIC_ERROR));
    EXPECT_EQ(Fake().reports.back().dwServiceSpecificExitCode, 1U);
}

TEST_F(ServiceRun, AHandlerThatCannotBeRegisteredServesNothing)
{
    Fake().register_error = ERROR_ACCESS_DENIED;

    EXPECT_EQ(Run(), 1);

    // No status can be reported, so the dispatcher would wait for ever.
    EXPECT_EQ(Fake().events, std::vector<std::string>{"end"});
    EXPECT_NE(Fake().end_code, 0U);
    EXPECT_TRUE(SaysAtRun("RegisterServiceCtrlHandlerW failed")) << RunErrors();
}

TEST_F(ServiceRun, FromAConsoleTheDaemonRunsAsAConsoleProgram)
{
    Fake().dispatcher_error = ERROR_FAILED_SERVICE_CONTROLLER_CONNECT;

    EXPECT_EQ(Run(), CONSOLE_EXIT);

    EXPECT_EQ(ConsoleRuns(), 1);
    EXPECT_TRUE(Fake().events.empty());
    EXPECT_TRUE(SaysAtRun("note: not started by the service control manager; "
                          "running as a console program\n"))
        << RunErrors();
}

TEST_F(ServiceRun, ADispatcherThatFailsOtherwiseIsAnError)
{
    Fake().dispatcher_error = ERROR_ACCESS_DENIED;

    EXPECT_EQ(Run(), 1);

    EXPECT_EQ(ConsoleRuns(), 0);
    EXPECT_TRUE(SaysAtRun("StartServiceCtrlDispatcherW failed")) << RunErrors();
}

} // namespace

#endif // _WIN32
