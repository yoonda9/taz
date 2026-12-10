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

#endif // TAZ_TESTS_HELPERS_H
