// Locates the helper executables the tests spawn (taz_test_sleeper, ...).
// They are looked up next to the running test binary, so a built tests
// directory can be copied to another path or machine and run there.

#ifndef TAZ_TESTS_HELPERS_H
#define TAZ_TESTS_HELPERS_H

// Returns the UTF-8 path of the helper `name` (no extension) in the running
// test binary's directory. The pointer stays valid for the life of the
// process. Aborts, naming the path, if the file is not there.
//
// Allocates, so a test that forks must call it before the fork.
const char *taz_test_helper(const char *name);

// Opcode values that no handler implements: the reserved ones of common.proto
// (UPDATE, SHELL_OPEN, SHELL_INPUT, SHELL_CLOSE, PIPELINE) and two unassigned
// ones. None may be dispatched or advertised.
constexpr unsigned short TAZ_TEST_UNIMPLEMENTED_OPCODES[] = {
    0x0006U, 0x0011U, 0x0012U, 0x0013U, 0x0050U, 0x0007U, 0xFFFFU};

#endif // TAZ_TESTS_HELPERS_H
