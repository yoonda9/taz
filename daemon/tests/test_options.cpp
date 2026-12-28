// Unit tests for options.c: tazd's command line, one row per behaviour. The
// error lines are compared whole, so a change of wording shows up here.

#include <string>
#include <vector>

#include <gtest/gtest.h>

#include "taz/options.h"

namespace
{

struct Parsed
{
    int rc;
    taz_options_t options;
    std::string line; // the line main prints, empty on success
    int show_usage;
};

Parsed Parse(std::vector<std::string> args)
{
    args.insert(args.begin(), "tazd");
    static std::vector<std::string> storage; // options.host points into it
    storage = std::move(args);
    std::vector<char *> argv;
    argv.reserve(storage.size() + 1);
    for (auto &a : storage)
    {
        argv.push_back(a.data());
    }
    argv.push_back(nullptr);

    Parsed p = {};
    taz_options_error_t error = {};
    p.rc = taz_options_parse(static_cast<int>(storage.size()), argv.data(),
                             &p.options, &error);
    if (p.rc != 0)
    {
        p.line = std::string(error.before) + error.argument + error.after;
        p.show_usage = error.show_usage;
    }
    return p;
}

TEST(Options, Defaults)
{
    const Parsed p = Parse({});
    ASSERT_EQ(p.rc, 0);
    EXPECT_EQ(p.options.action, TAZ_OPTIONS_RUN);
    EXPECT_STREQ(p.options.host, "127.0.0.1");
    EXPECT_EQ(p.options.port, 0);
}

TEST(Options, HostAndPortInEitherOrderAndTheLastOneWins)
{
    for (const auto &args : std::vector<std::vector<std::string>>{
             {"--host", "::1", "--port", "7"},
             {"--port", "7", "--host", "::1"},
             {"--host", "a", "--port", "1", "--host", "::1", "--port", "7"}})
    {
        const Parsed p = Parse(args);
        ASSERT_EQ(p.rc, 0);
        EXPECT_STREQ(p.options.host, "::1");
        EXPECT_EQ(p.options.port, 7);
    }
}

// The literal is judged by the listener, not here.
TEST(Options, HostTakesTheNextArgumentWhateverItIs)
{
    for (const std::string host : {"--port", "", "not-an-address"})
    {
        const Parsed p = Parse({"--host", host});
        ASSERT_EQ(p.rc, 0) << host;
        EXPECT_EQ(p.options.host, host);
    }
}

TEST(Options, PortsAccepted)
{
    const std::vector<std::pair<std::string, int>> rows = {
        {"0", 0},  {"65535", 65535}, {"+7", 7},  {" 7", 7},
        {"-0", 0}, {"", 0},          {"010", 10}};
    for (const auto &[text, port] : rows)
    {
        const Parsed p = Parse({"--port", text});
        ASSERT_EQ(p.rc, 0) << "'" << text << "'";
        EXPECT_EQ(p.options.port, port) << "'" << text << "'";
    }
}

TEST(Options, PortsRefusedWithoutUsage)
{
    for (const std::string text : {"65536", "-1", "12x", "x", "7 ", "0x10",
                                   "99999999999999999999", "--version"})
    {
        const Parsed p = Parse({"--port", text});
        EXPECT_NE(p.rc, 0) << text;
        EXPECT_EQ(p.line, "invalid port '" + text + "'");
        EXPECT_EQ(p.show_usage, 0) << text;
    }
}

TEST(Options, MissingValue)
{
    for (const std::string option : {"--host", "--port"})
    {
        const Parsed p = Parse({option});
        EXPECT_NE(p.rc, 0);
        EXPECT_EQ(p.line, option + " requires an argument");
        EXPECT_EQ(p.show_usage, 1);
    }
}

TEST(Options, UnknownOption)
{
    const std::string huge = "--bogus" + std::string(5000, 'x');
    for (const std::string &option :
         {std::string("--bogus"), std::string(""), huge})
    {
        const Parsed p = Parse({option});
        EXPECT_NE(p.rc, 0);
        EXPECT_EQ(p.line, "unknown option '" + option + "'");
        EXPECT_EQ(p.show_usage, 1);
    }
}

TEST(Options, ServiceSpellingsAreUnknownOptions)
{
    for (const std::string option : {"service", "--service"})
    {
        const Parsed p = Parse({option});
        EXPECT_NE(p.rc, 0);
        EXPECT_EQ(p.line, "unknown option '" + option + "'");
        EXPECT_EQ(p.show_usage, 1);
    }
}

TEST(Options, VersionReturnsAtOnce)
{
    for (const auto &args :
         std::vector<std::vector<std::string>>{{"--version"},
                                               {"--version", "--bogus"},
                                               {"--port", "7", "--version"}})
    {
        const Parsed p = Parse(args);
        ASSERT_EQ(p.rc, 0);
        EXPECT_EQ(p.options.action, TAZ_OPTIONS_VERSION);
    }
}

TEST(Options, AnEarlierErrorWinsOverVersion)
{
    const Parsed p = Parse({"--bogus", "--version"});
    EXPECT_NE(p.rc, 0);
    EXPECT_EQ(p.line, "unknown option '--bogus'");
}

} // namespace
