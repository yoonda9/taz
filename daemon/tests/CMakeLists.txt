# Unit tests are C++ (GoogleTest) calling the daemon's C headers. The C++
# language and standard are enabled at the top level (only when
# TAZ_BUILD_TESTS is on) so Conan builds gtest with the same settings.
find_package(GTest REQUIRED CONFIG)
include(GoogleTest)

# Cross-platform sleeper child for the exec timeout/cancel tests below: a
# tiny, shell-free executable that just sleeps. Test-only, not installed.
add_executable(taz_test_sleeper sleeper.c)
target_link_libraries(taz_test_sleeper PRIVATE taz_warnings libuv::uv_a)

# POSIX-only helper for the exec on-exit-hook test: forks a grandchild that
# inherits stdout and briefly outlives it. Test-only, not installed; compiles
# (as a no-op) on Windows too, so this stays off the build's platform split.
add_executable(taz_test_grandchild grandchild.c)
target_link_libraries(taz_test_grandchild PRIVATE taz_warnings libuv::uv_a)

# Cross-platform helper for the exec tree-kill tests: spawns the sleeper as a
# grandchild, records its pid, then sleeps. Test-only, not installed.
add_executable(taz_test_treeparent treeparent.c)
target_link_libraries(taz_test_treeparent PRIVATE taz_warnings libuv::uv_a)

# Cross-platform helper for the DETACH FAILED tests: exits immediately with
# a caller-chosen status. Test-only, not installed.
add_executable(taz_test_exiter exiter.c)
target_link_libraries(taz_test_exiter PRIVATE taz_warnings)

# Cross-platform helper for the remote suite: prints its argv, copies stdin,
# writes stderr, reports env and cwd, emits N bytes and exits with a chosen
# status, so a target without a shell or Python can still be driven.
# Test-only, not installed.
add_executable(taz_test_echo echo.c)
target_link_libraries(taz_test_echo PRIVATE taz_warnings)
if(WIN32)
    # GetUserNameA (the whoami action) lives in advapi32.
    target_link_libraries(taz_test_echo PRIVATE advapi32)
endif()

# The printf conversions the daemon uses, checked against the C99 results.
# Plain C, so it formats through the same CRT configuration as the daemon.
add_executable(taz_test_format format_conformance.c)
target_link_libraries(taz_test_format PRIVATE taz_warnings)
add_test(NAME taz_format_conformance COMMAND taz_test_format)

add_executable(
    taz_tests
    helpers.cpp
    test_proto.cpp
    test_frame.cpp
    test_reassembly.cpp
    test_payload.cpp
    test_host_info.cpp
    test_dispatch.cpp
    test_connection.cpp
    test_server.cpp
    test_config.cpp
    test_log.cpp
    test_task_registry.cpp
    test_task.cpp
    test_timeout.cpp
    test_run_as.cpp
    test_run_as_name.cpp
    test_run_as_win32.cpp
    test_win32_compat.cpp
    test_error.cpp
    test_response.cpp
    test_exec.cpp
    test_command.cpp
    test_detach.cpp
    test_task_status.cpp
    test_task_cancel.cpp
    test_lifetime.cpp
    test_shutdown.cpp
    test_restart.cpp
    test_restart_args.cpp
    test_cmdline.cpp
    test_options.cpp
    test_service.cpp
    test_service_win32.cpp
    test_daemon.cpp
    test_work.cpp
    test_fsutil.cpp
    test_crc32c.cpp
    test_sha256.cpp
    test_file.cpp
    test_file_transfer.cpp
    test_dir.cpp
    test_process_linux.cpp
    test_process_platform.cpp
    test_process.cpp
    test_process_monitor.cpp)
# taz::proto comes in transitively via taz_core; taz_cxx_warnings carries C++
# warning flags without the C-only -Wstrict-prototypes/-Wmissing-prototypes.
target_link_libraries(taz_tests PRIVATE taz_core taz_cxx_warnings
                                        GTest::gtest_main)
# Private handler headers (e.g. handlers/command.h) live under src/, which
# taz_core does not expose publicly.
target_include_directories(taz_tests PRIVATE ${CMAKE_SOURCE_DIR}/src)
# The tests spawn these from their own directory (helpers.h), so they must be
# built whenever taz_tests is.
add_dependencies(taz_tests taz_test_sleeper taz_test_grandchild
                 taz_test_treeparent taz_test_exiter taz_test_echo)

gtest_discover_tests(taz_tests)

# --version names a forced-fallbacks build, and only that one.
if(WIN32)
    add_test(NAME taz_version_marker COMMAND tazd --version)
    if(TAZ_DAEMON_FORCED_FALLBACKS)
        set_tests_properties(
            taz_version_marker PROPERTIES PASS_REGULAR_EXPRESSION
                                          "legacy fallbacks: forced")
    else()
        set_tests_properties(
            taz_version_marker PROPERTIES FAIL_REGULAR_EXPRESSION
                                          "legacy fallbacks")
    endif()
endif()
