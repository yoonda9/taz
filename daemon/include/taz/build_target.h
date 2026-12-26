#ifndef TAZ_BUILD_TARGET_H
#define TAZ_BUILD_TARGET_H

/* The OS family and architecture this daemon was built for, in the names the
 * protocol uses: TAZ_BUILD_OS is HostInfo's os_family and the first half of
 * VERSION's platform; TAZ_BUILD_ARCH is HostInfo's process_arch and the second
 * half of platform. */

#if defined(_WIN32) || defined(_WIN64)
#define TAZ_BUILD_OS "windows"
#elif defined(__linux__)
#define TAZ_BUILD_OS "linux"
#elif defined(__APPLE__)
#define TAZ_BUILD_OS "darwin"
#else
#define TAZ_BUILD_OS "unknown"
#endif

/* MSVC's ARM64EC defines _M_X64 and _M_ARM64EC, not _M_ARM64, so such a build
 * reports amd64: the x64 ABI it presents. */
#if defined(_M_ARM64) || defined(__aarch64__)
#define TAZ_BUILD_ARCH "arm64"
#elif defined(_M_X64) || defined(__x86_64__)
#define TAZ_BUILD_ARCH "amd64"
#elif defined(_M_IX86) || defined(__i386__)
#define TAZ_BUILD_ARCH "386"
#else
#define TAZ_BUILD_ARCH "unknown"
#endif

#endif /* TAZ_BUILD_TARGET_H */
