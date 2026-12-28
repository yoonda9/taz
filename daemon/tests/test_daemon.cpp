// Unit tests for the run function both ways of running the daemon share
// (taz/daemon.h). The operations table is a fake that records every call: a
// RESTART never reaches the real re-exec, and libuv's process-wide teardown,
// which may run only once, is left alone, so the function can run repeatedly.

#include <cstdlib>
#include <string>
#include <vector>

#include <gtest/gtest.h>
#include <uv.h>

#include "taz/daemon.h"
#include "taz/log.h"
#include "taz/platform.h"
#include "taz/server.h"
#include "taz/shutdown.h"
#include "taz/work.h"

namespace
{

constexpr int kFinishedCode = 42;

struct Fake
{
    std::vector<std::string> calls;
    std::vector<taz_shutdown_mode_t> modes;
    std::vector<taz_shutdown_mode_t> requests; // made from the loop
    std::vector<std::string> restart_argv;
    uv_timer_t timer = {};
    uv_timer_t stop_path = {}; // open until loop_returned
    taz_server_t *server = nullptr;
    bool listener_closing_at_first_notify = false;
    int status = 0;
    int port = 0;
};

Fake &Self(void *ctx)
{
    return *static_cast<Fake *>(ctx);
}

void Starting(void *ctx)
{
    Self(ctx).calls.emplace_back("starting");
}

void OpenStopPath(void *ctx, uv_loop_t *loop)
{
    Fake &fake = Self(ctx);
    fake.calls.emplace_back("open_stop_path");
    // A handle left open when the loop is closed fails the run.
    ASSERT_EQ(uv_timer_init(loop, &fake.stop_path), 0);
    uv_unref(reinterpret_cast<uv_handle_t *>(&fake.stop_path));
}

void MakeRequests(uv_timer_t *timer)
{
    const Fake &fake = Self(timer->data);
    uv_close(reinterpret_cast<uv_handle_t *>(timer), nullptr);
    for (const taz_shutdown_mode_t mode : fake.requests)
    {
        taz_shutdown_request(mode);
    }
}

void RequestFromLoop(Fake *fake, uv_loop_t *loop)
{
    ASSERT_EQ(uv_timer_init(loop, &fake->timer), 0);
    fake->timer.data = fake;
    ASSERT_EQ(uv_timer_start(&fake->timer, MakeRequests, 0U, 0U), 0);
}

void Listening(void *ctx, taz_server_t *server)
{
    Fake &fake = Self(ctx);
    fake.calls.emplace_back("listening");
    fake.port = server->port;
    fake.server = server;
    RequestFromLoop(&fake, &server->loop);
}

void ShuttingDown(void *ctx, taz_shutdown_mode_t mode)
{
    Fake &fake = Self(ctx);
    fake.calls.emplace_back("shutting_down");
    if (fake.modes.empty())
    {
        fake.listener_closing_at_first_notify =
            uv_is_closing(reinterpret_cast<const uv_handle_t *>(
                &fake.server->handle)) != 0;
    }
    fake.modes.push_back(mode);
}

void LoopReturned(void *ctx)
{
    Fake &fake = Self(ctx);
    fake.calls.emplace_back("loop_returned");
    uv_close(reinterpret_cast<uv_handle_t *>(&fake.stop_path), nullptr);
}

void Release(void *ctx)
{
    Self(ctx).calls.emplace_back("release");
    taz_platform_flush();
    taz_log_shutdown();
}

int Finished(void *ctx, int status, char *const *restart_argv)
{
    Fake &fake = Self(ctx);
    fake.calls.emplace_back("finished");
    fake.status = status;
    for (char *const *arg = restart_argv; arg != nullptr && *arg != nullptr;
         ++arg)
    {
        fake.restart_argv.emplace_back(*arg);
    }
    return kFinishedCode;
}

const taz_daemon_ops_t kFakeOps = {
    Starting,     OpenStopPath, Listening, ShuttingDown,
    LoopReturned, Release,      Finished,  1};

// A way of running the daemon with no notification and no use for a
// successor's command line; the requests start with the stop path.
void OpenStopPathAndRequest(void *ctx, uv_loop_t *loop)
{
    Fake &fake = Self(ctx);
    fake.calls.emplace_back("open_stop_path");
    RequestFromLoop(&fake, loop);
}

const taz_daemon_ops_t kQuietOps = {nullptr,  OpenStopPathAndRequest,
                                    nullptr,  nullptr,
                                    nullptr,  Release,
                                    Finished, 0};

int RunDaemon(Fake *fake, const char *host, int port,
              const taz_daemon_ops_t *ops = &kFakeOps)
{
    char arg0[] = "tazd";
    char arg1[] = "--port";
    char arg2[] = "0";
    std::vector<char *> argv = {arg0, arg1, arg2, nullptr};
    taz_daemon_config_t config = {};
    config.host = host;
    config.port = port;
    config.argc = 3;
    config.argv = argv.data();
    config.ops = ops;
    config.context = fake;

    testing::internal::CaptureStdout();
    testing::internal::CaptureStderr();
    const int rc = taz_daemon_run(&config);
    (void)testing::internal::GetCapturedStdout();
    (void)testing::internal::GetCapturedStderr();

    taz_work_reset_for_tests();
    taz_shutdown_reset_for_tests();
    return rc;
}

std::vector<std::string> ServedCalls()
{
    return {"starting",      "open_stop_path", "listening", "shutting_down",
            "loop_returned", "release",        "finished"};
}

TEST(Daemon, StopRunsTheOperationsInOrder)
{
    Fake fake;
    fake.requests = {TAZ_SHUTDOWN_STOP};

    EXPECT_EQ(RunDaemon(&fake, "127.0.0.1", 0), kFinishedCode);

    EXPECT_EQ(fake.calls, ServedCalls());
    EXPECT_EQ(fake.modes,
              (std::vector<taz_shutdown_mode_t>{TAZ_SHUTDOWN_STOP}));
    EXPECT_EQ(fake.status, 0);
    EXPECT_TRUE(fake.restart_argv.empty());
    EXPECT_FALSE(fake.listener_closing_at_first_notify);
}

TEST(Daemon, RestartHandsTheBoundPortToFinished)
{
    Fake fake;
    fake.requests = {TAZ_SHUTDOWN_RESTART};

    EXPECT_EQ(RunDaemon(&fake, "127.0.0.1", 0), kFinishedCode);

    EXPECT_EQ(fake.calls, ServedCalls());
    EXPECT_EQ(fake.status, 0);
    ASSERT_GT(fake.port, 0);
    ASSERT_EQ(fake.restart_argv.size(), 3U);
    EXPECT_EQ(fake.restart_argv[1], "--port");
    EXPECT_EQ(fake.restart_argv[2], std::to_string(fake.port));
}

TEST(Daemon, AStopThatOverridesARestartLeavesNoRestartArgv)
{
    Fake fake;
    fake.requests = {TAZ_SHUTDOWN_RESTART, TAZ_SHUTDOWN_STOP};

    EXPECT_EQ(RunDaemon(&fake, "127.0.0.1", 0), kFinishedCode);

    EXPECT_EQ(fake.modes, (std::vector<taz_shutdown_mode_t>{
                              TAZ_SHUTDOWN_RESTART, TAZ_SHUTDOWN_STOP}));
    EXPECT_TRUE(fake.restart_argv.empty());
}

TEST(Daemon, ARestartWithoutNotificationsBuildsNoRestartArgv)
{
    Fake fake;
    fake.requests = {TAZ_SHUTDOWN_RESTART};

    EXPECT_EQ(RunDaemon(&fake, "127.0.0.1", 0, &kQuietOps), kFinishedCode);

    EXPECT_EQ(fake.calls, (std::vector<std::string>{"open_stop_path", "release",
                                                    "finished"}));
    EXPECT_EQ(fake.status, 0);
    EXPECT_TRUE(fake.restart_argv.empty());
}

TEST(Daemon, ABadHostReleasesAndFinishesWithTheFailure)
{
    Fake fake;

    EXPECT_EQ(RunDaemon(&fake, "not-an-address", 0), kFinishedCode);

    EXPECT_EQ(fake.calls,
              (std::vector<std::string>{"starting", "release", "finished"}));
    EXPECT_NE(fake.status, 0);
}

TEST(Daemon, ATakenPortReleasesAndFinishesWithTheFailure)
{
    taz_server_t holder{};
    testing::internal::CaptureStderr();
    ASSERT_EQ(
        taz_server_start(&holder, "127.0.0.1", 0, [](uv_stream_t *, int) {}),
        0);
    (void)testing::internal::GetCapturedStderr();
    Fake fake;

    EXPECT_EQ(RunDaemon(&fake, "127.0.0.1", holder.port), kFinishedCode);

    EXPECT_EQ(fake.calls,
              (std::vector<std::string>{"starting", "release", "finished"}));
    EXPECT_EQ(fake.status, UV_EADDRINUSE);

    taz_server_close_listener(&holder);
    ASSERT_EQ(uv_run(&holder.loop, UV_RUN_DEFAULT), 0);
    ASSERT_EQ(uv_loop_close(&holder.loop), 0);
}

TEST(Daemon, RunsASecondTimeInOneProcess)
{
    for (int round = 0; round < 2; round++)
    {
        SCOPED_TRACE(round);
        Fake fake;
        fake.requests = {TAZ_SHUTDOWN_STOP};

        EXPECT_EQ(RunDaemon(&fake, "127.0.0.1", 0), kFinishedCode);
        EXPECT_EQ(fake.calls, ServedCalls());
    }
}

} // namespace
