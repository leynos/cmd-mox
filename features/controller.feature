Feature: CmdMox basic functionality
  Scenario: stubbed command execution
    Given a CmdMox controller
    And the command "hi" is stubbed to return "hello"
    When I replay the controller
    And I run the command "hi"
    Then the output should be "hello"
    When I verify the controller
    Then the journal should contain 1 invocation of "hi"

  Scenario: windows shim launchers are generated
    Given a CmdMox controller
    And windows shim launchers are enabled
    And the platform override is "win32"
    And the command "winshim" is stubbed to return "windows"
    When I replay the controller
    And I run the command "winshim"
    Then the output should be "windows"
    And the shim for "winshim" should end with ".cmd"

  Scenario: shim forwards stdout stderr and exit code
    Given a CmdMox controller
    And the command "shimcmd" is stubbed to return stdout "shim says" stderr "warn" exit code 3
    When I replay the controller
    And I run the command "shimcmd" expecting failure
    Then the output should be "shim says"
    And the stderr should contain "warn"
    And the exit code should be 3
    When I verify the controller
    Then the journal should contain 1 invocation of "shimcmd"
    And the journal entry for "shimcmd" should record stdout "shim says" stderr "warn" exit code 3

  Scenario: shim merges environment overrides across invocations
    Given a CmdMox controller
    And the command "seedshim" seeds shim env var "ALPHA"="one"
    And the command "propagateshim" expects shim env var "ALPHA"="one" and seeds "BETA"="two"
    And the command "inspectshim" records shim env vars "ALPHA"="one" and "BETA"="two"
    When I replay the controller
    And I run the shim sequence "seedshim propagateshim inspectshim"
    Then the output should be "one+two"
    When I verify the controller
    Then the journal should contain 1 invocation of "seedshim"
    And the journal should contain 1 invocation of "propagateshim"
    And the journal should contain 1 invocation of "inspectshim"

  Scenario: register command repairs broken shims during replay
    Given a CmdMox controller
    And the command "repair" is stubbed to return "fixed"
    When I replay the controller
    And the shim for "repair" is broken
    And I register the command "repair" during replay
    And I run the command "repair"
    Then the output should be "fixed"
    When I verify the controller
    Then the journal should contain 1 invocation of "repair"

  Scenario: mocked command execution
    Given a CmdMox controller
    And the command "hi" is mocked to return "hello"
    When I replay the controller
    And I run the command "hi"
    Then the output should be "hello"
    When I verify the controller
    Then the journal should contain 1 invocation of "hi"

  Scenario: spy records invocation
    Given a CmdMox controller
    And the command "hi" is spied to return "hello"
    When I replay the controller
    And I run the command "hi"
    Then the output should be "hello"
    When I verify the controller
    Then the spy "hi" should record 1 invocation

  Scenario: replay-backed spy serves recorded response
    Given a CmdMox controller
    And a git replay fixture exists
    And the command "git" is spied with that replay fixture
    When I replay the controller
    And I run the command "git" with arguments "status"
    Then the output should be "ok"
    When I verify the controller
    Then the spy "git" should record 1 invocation
    And the journal should contain 1 invocation of "git"

  Scenario: replay-backed spy applies expectation environment
    Given a CmdMox controller
    And a git replay fixture exists
    And the command "git" is spied with that replay fixture
    And the command "git" requires env var "EXPECT_ENV"="VALUE"
    When I replay the controller
    And I run the command "git" with arguments "status"
    Then the output should be "ok"
    When I verify the controller
    Then the journal entry for "git" should record arguments "status" stdin "<empty>" env var "EXPECT_ENV"="VALUE"

  Scenario: replay-backed spy fails verification when fixture recordings remain unused
    Given a CmdMox controller
    And a git replay fixture exists
    And the command "git" is spied with that replay fixture
    When I replay the controller
    And I verify the controller expecting an VerificationError
    Then the verification error message should contain "Not all fixture recordings were consumed during replay"

  Scenario: body exception carries the suppressed verification failure
    Given a CmdMox controller
    And a git replay fixture exists
    And the command "git" is spied with that replay fixture
    When the replay body raises an error
    Then the body error should note the verification failure
    And the controller should be verified and cleaned up

  Scenario: strict replay mismatch fails during invocation handling
    Given a CmdMox controller
    And a git replay fixture exists
    And the command "git" is spied with that replay fixture
    When the controller handles the invocation for "git" with arguments "commit" expecting UnexpectedCommandError
    Then the invocation error message should contain "No fixture recording matches"
    And the spy "git" should record 0 invocation
    And the journal should contain 0 invocation of "git"

  Scenario: replay-backed spy consumes duplicate recordings in order
    Given a CmdMox controller
    And a git replay fixture with recordings "first" and "second" exists
    And the command "git" is spied with that replay fixture
    When I replay the controller
    And I run the command "git" with arguments "status"
    Then the output should be "first"
    When I run the command "git" with arguments "status"
    Then the output should be "second"
    When I verify the controller
    Then the spy "git" should record 2 invocation

  Scenario: exhausted strict replay fails the shim run but not verification
    Given a CmdMox controller
    And a git replay fixture exists
    And the command "git" is spied with that replay fixture
    When I replay the controller
    And I run the command "git" with arguments "status"
    Then the output should be "ok"
    When I run the command "git" with arguments "status" allowing failure
    Then the exit code should be 1
    And the stderr should contain "No fixture recording matches: git status"
    When I verify the controller
    Then the spy "git" should record 1 invocation

  Scenario: strict replay miss redacts sensitive arguments
    Given a CmdMox controller
    And a git replay fixture exists
    And the command "git" is spied with that replay fixture
    When I replay the controller
    And I run the command "git" with arguments "status"
    Then the output should be "ok"
    When I run the command "git" with arguments "--token s3cret-replay" allowing failure
    Then the exit code should be 1
    And the stderr should contain "No fixture recording matches: git --token <redacted>"
    And the stderr should not contain "s3cret-replay"

  Scenario: corrupt replay fixture is rejected when configuring the spy
    Given a CmdMox controller
    And a corrupt git replay fixture exists
    When the command "git" is spied with that replay fixture expecting an error
    Then the replay error message should contain "Invalid fixture schema"
    And the spy "git" should not have a replay session attached

  Scenario: fuzzy replay mismatch falls back to spy response before verify-time failure
    Given a CmdMox controller
    And a git replay fixture exists
    And the command "git" is spied with fuzzy replay and fallback "fallback"
    When I replay the controller
    And I run the command "git" with arguments "commit"
    Then the output should be "fallback"
    When I verify the controller expecting an VerificationError
    Then the verification error message should contain "Not all fixture recordings were consumed during replay"
    And the spy "git" should record 1 invocation
    And the journal should contain 1 invocation of "git"

  Scenario: spy assertion helpers
    Given a CmdMox controller
    And the command "hi" is spied to return "hello"
    And the command "bye" is spied to return "goodbye"
    When I replay the controller
    And I run the command "hi" with arguments "foo bar"
    When I verify the controller
    Then the spy "hi" should have been called
    And the spy "hi" should have been called with arguments "foo bar"
    And the spy "bye" should not have been called

  Scenario: spy assertion on a mock is a usage error
    Given a CmdMox controller
    And the command "hi" is mocked to return "hello"
    When I call assert_called on the mock "hi" expecting a TypeError
    Then the spy assertion error message should contain "assert_called() is only valid for spies"

  Scenario: spy explicit call count is verified
    Given a CmdMox controller
    And the command "hi" is spied to return "hello" times 2
    When I replay the controller
    And I run the command "hi"
    And I run the command "hi"
    When I verify the controller
    Then the spy "hi" should record 2 invocation

  Scenario: spy explicit call count under-count fails verification
    Given a CmdMox controller
    And the command "hi" is spied to return "hello" times called 2
    When I replay the controller
    And I run the command "hi"
    When I verify the controller expecting an UnfulfilledExpectationError
    Then the verification error message should contain "Unfulfilled expectation."
    And the verification error message should contain "expected calls=2"
    And the verification error message should contain "Observed calls"

  Scenario: spy explicit call count over-count fails verification
    Given a CmdMox controller
    And the command "hi" is spied to return "hello" times called 1
    When I replay the controller
    And I run the command "hi"
    And I run the command "hi"
    When I verify the controller expecting an UnexpectedCommandError
    Then the verification error message should contain "Unexpected additional invocation."
    And the verification error message should contain "expected calls=1"

  Scenario: journal preserves invocation order
    Given a CmdMox controller
    And the command "foo" is mocked to return "one" times 2
    And the command "bar" is spied to return "two"
    When I replay the controller
    And I run the command "foo"
    And I run the command "bar"
    And I run the command "foo"
    When I verify the controller
    Then the journal order should be foo,bar,foo
    And the mock "foo" should record 2 invocation
    And the spy "bar" should record 1 invocation

  Scenario: times alias maps to times_called
    Given a CmdMox controller
    And the command "first" is mocked to return "one" times 2
    And the command "second" is mocked to return "two" times called 2
    When I replay the controller
    And I run the command "first"
    And I run the command "first"
    And I run the command "second"
    And I run the command "second"
    When I verify the controller
    Then the mock "first" should record 2 invocation
    And the mock "second" should record 2 invocation

  Scenario: zero-count mock is not invoked
    Given a CmdMox controller
    And the command "blocked" is mocked to return "ok" times 0
    When I replay the controller
    When I verify the controller
    Then the mock "blocked" should record 0 invocation

  Scenario: zero-count mock is invoked once
    Given a CmdMox controller
    And the command "blocked" is mocked to return "ok" times 0
    When I replay the controller
    And I run the command "blocked"
    Then the output should be "ok"
    And the exit code should be 0
    When I verify the controller expecting an UnexpectedCommandError
    Then the verification error message should contain "Unexpected additional invocation."
    And the verification error message should contain "expected calls=0"
    And the mock "blocked" should record 1 invocation

  Scenario: invalid spy count is rejected and leaves the spy permissive
    Given a CmdMox controller
    And the command "first" is spied to return "one"
    And the command "second" is spied to return "two"
    When requesting an invalid count of -1 on the spy "first" using times raises ValueError
    And requesting an invalid count of -1 on the spy "second" using times_called raises ValueError
    When I replay the controller
    And I run the command "first"
    And I run the command "first"
    And I run the command "second"
    And I run the command "second"
    When I verify the controller
    Then the spy "first" should record 2 invocation
    And the spy "second" should record 2 invocation

  Scenario: context manager usage
    Given a CmdMox controller
    And the command "hi" is stubbed to return "hello"
    When I run the command "hi" using a with block
    Then the output should be "hello"
    Then the journal should contain 1 invocation of "hi"

  Scenario: replay cleanup handles interrupts
    Given a CmdMox controller
    And replay startup is interrupted by KeyboardInterrupt
    When I replay the controller expecting an interrupt
    Then the shim directory should be cleaned up after interruption
    And the IPC socket should be cleaned up after interruption

  Scenario: replay is idempotent during replay phase
    Given a CmdMox controller
    And the command "hi" is stubbed to return "hello"
    When I replay the controller
    And I replay the controller again
    And I run the command "hi"
    Then the output should be "hello"
    When I verify the controller
    Then the journal should contain 1 invocation of "hi"

  Scenario: replay fails when environment disappears during startup
    Given a CmdMox controller
    And the replay environment is invalidated during startup
    When I replay the controller expecting a missing environment error
    Then the replay error message should contain "Replay shim directory is missing"

  Scenario: stub runs dynamic handler
    Given a CmdMox controller
    And the command "dyn" is stubbed to run a handler
    When I replay the controller
    And I run the command "dyn"
    Then the output should be "handled"
    When I verify the controller
    Then the journal should contain 1 invocation of "dyn"

  Scenario: ordered mocks match arguments
    Given a CmdMox controller
    And the command "first" is mocked with args "a" returning "one" in order
    And the command "second" is mocked with args "b" returning "two" in order
    When I replay the controller
    And I run the command "first" with arguments "a"
    And I run the command "second" with arguments "b"
    When I verify the controller
    Then the journal order should be first,second

  Scenario: any_order mock can run before ordered expectation
    Given a CmdMox controller
    And the command "first" is mocked with args "a" returning "one" in order
    And the command "second" is mocked with args "b" returning "two" any order
    When I replay the controller
    And I run the command "second" with arguments "b"
    And I run the command "first" with arguments "a"
    When I verify the controller
    Then the journal order should be second,first

  Scenario: ordering configured through the expectation object
    Given a CmdMox controller
    And the command "first" is mocked with args "a" returning "one"
    And the command "second" is mocked with args "b" returning "two"
    And the expectation for "first" is marked in order
    And the expectation for "second" is marked in order
    When I replay the controller
    And I run the command "second" with arguments "b"
    And I run the command "first" with arguments "a"
    When I verify the controller expecting an UnexpectedCommandError
    Then the verification error message should contain "Ordered expectation violated"

  Scenario: environment variables can be injected
    Given a CmdMox controller
    And the host environment does not define "HELLO"
    And the command "envcmd" is stubbed with env var "HELLO"="WORLD"
    When I replay the controller
    And I run the command "envcmd"
    Then the output should be "WORLD"
    And the host environment should not define "HELLO"
    When I verify the controller
    Then the journal should contain 1 invocation of "envcmd"

  Scenario: canned responses inherit injected environment
    Given a CmdMox controller
    And the command "envmock" is mocked with env var "HELLO"="WORLD" returning "done"
    When I replay the controller
    And I run the command "envmock"
    Then the output should be "done"
    When I verify the controller
    Then the journal should contain 1 invocation of "envmock"

  Scenario: passthrough spy merges expectation environment
    Given a CmdMox controller
    And the command "echo" is spied to passthrough
    And the command "echo" requires env var "EXPECT_ENV"="VALUE"
    When I replay the controller
    And I run the command "echo" with arguments "<empty>" using stdin "<empty>" and env var "EXTRA"="provided"
    When I verify the controller
    Then the journal entry for "echo" should record arguments "<empty>" stdin "<empty>" env var "EXPECT_ENV"="VALUE"
    And the journal entry for "echo" should record arguments "<empty>" stdin "<empty>" env var "EXTRA"="provided"

  Scenario: passthrough spy executes real command
    Given a CmdMox controller
    And the command "echo" is spied to passthrough
    When I replay the controller
    And I run the command "echo" with arguments "hello"
    Then the output should be "hello"
    When I verify the controller
    Then the spy "echo" should record 1 invocation
    And the spy "echo" call count should be 1

  Scenario: run a command with a double-quoted operand
    Given a CmdMox controller
    And the command "echo" is spied to passthrough
    When I replay the controller
    And I run the command "echo" with arguments "hello "world peace""
    Then the output should be "hello world peace"
    And the journal entry for "echo" should record arguments "hello 'world peace'"
    When I verify the controller

  Scenario: explicitly counted passthrough spy is satisfied by a real call
    Given a CmdMox controller
    And the command "echo" is spied to passthrough times 1
    When I replay the controller
    And I run the command "echo" with arguments "hello"
    Then the output should be "hello"
    When I verify the controller
    Then the spy "echo" should record 1 invocation

  Scenario: passthrough spy handles missing command
    Given a CmdMox controller
    And the command "bogus" is spied to passthrough
    When I replay the controller
    And I run the command "bogus" expecting failure
    Then the exit code should be 127
    And the stderr should contain "not found"
    When I verify the controller
    Then the spy "bogus" should record 1 invocation

  Scenario: passthrough spy handles permission error
    Given a CmdMox controller
    And the command "dummycmd" is spied to passthrough
    And the command "dummycmd" resolves to a non-executable file
    When I replay the controller
    And I run the command "dummycmd" expecting failure
    Then the exit code should be 126
    And the stderr should contain "not executable"
    When I verify the controller
    Then the spy "dummycmd" should record 1 invocation

  Scenario: passthrough spy handles timeout
    Given a CmdMox controller
    And the command "echo" is spied to passthrough
    And the command "echo" will timeout
    When I replay the controller
    And I run the command "echo" expecting failure
    Then the exit code should be 124
    And the stderr should contain "timeout after 30 seconds"
    When I verify the controller
    Then the spy "echo" should record 1 invocation

  Scenario: mock matches arguments with comparators
    Given a CmdMox controller
    And the command "flex" is mocked to return "ok" with comparator args
    When I replay the controller
    And I run the command "flex" with arguments "anything 123 foo7 barbar bazooka HELLO"
    Then the output should be "ok"
    When I verify the controller
    Then the journal should contain 1 invocation of "flex"

  Scenario: comparator argument count mismatch is reported
    Given a CmdMox controller
    And the command "flexfail" is mocked to return "ok" with comparator args
    When I replay the controller
    And I run the command "flexfail" with arguments "alpha beta"
    When I verify the controller expecting an UnexpectedCommandError
    Then the verification error message should contain "expected 6 args but got 2"

  Scenario: comparator matchers missing results in mismatch
    Given a CmdMox controller
    And the command "flexmissing" is mocked to return "ok" with comparator args
    And the matcher list for "flexmissing" disappears during matching
    When I replay the controller
    And I run the command "flexmissing" with arguments "anything 123 foo7 barbar bazooka HELLO"
    When I verify the controller expecting an UnexpectedCommandError
    Then the verification error message should contain "args, stdin, or env mismatch"

  Scenario: journal captures invocation details
    Given a CmdMox controller
    And the command "rec" is stubbed to return "ok"
    When I replay the controller
    And I run the command "rec" with arguments "alpha beta" using stdin "payload" and env var "EXTRA"="42"
    And I set environment variable "EXTRA" to "99"
    When I verify the controller
    Then the journal entry for "rec" should record arguments "alpha beta" stdin "payload" env var "EXTRA"="42"
    And the journal entry for "rec" should record stdout "ok" stderr "" exit code 0

  Scenario: journal prunes excess entries
    Given a CmdMox controller with max journal size 2
    And the command "alpha" is stubbed to return "ok"
    And the command "beta" is stubbed to return "ok"
    And the command "gamma" is stubbed to return "ok"
    When I replay the controller
    And I run the command "alpha"
    And I run the command "beta"
    And I run the command "gamma"
    When I verify the controller
    Then the journal should contain 1 invocation of "beta"
    And the journal should contain 1 invocation of "gamma"
    And the journal should contain 0 invocations of "alpha"
    And the journal order should be beta,gamma

  Scenario: bounded journal still reports an evicted unexpected command
    Given a CmdMox controller with max journal size 1
    And the command "rm" is registered without a double
    And the command "ok" is stubbed to return "ok"
    When I replay the controller
    And I run the command "rm"
    And I run the command "ok"
    When I verify the controller expecting an UnexpectedCommandError
    Then the verification error message should contain "Unexpected command invocation."
    And the journal should contain 0 invocations of "rm"
    And the journal should contain 1 invocation of "ok"

  Scenario: invalid max journal size is rejected
    Given creating a CmdMox controller with max journal size -1 fails

  Scenario: verification reports unexpected invocation details
    Given a CmdMox controller
    And the command "git" is mocked with args "status" returning "ok" any order
    When I replay the controller
    And I run the command "git" with arguments "commit"
    When I verify the controller expecting an UnexpectedCommandError
    Then the verification error message should contain "Unexpected command invocation."
    And the verification error message should contain "git('status')"
    And the verification error message should contain "git('commit')"

  Scenario: verification redacts sensitive environment values
    Given a CmdMox controller
    And the command "deploy" is mocked with args "--expected" returning "ok"
    And the command "deploy" requires env var "API_KEY"="leaked-secret"
    When I replay the controller
    And I set environment variable "API_KEY" to "leaked-secret"
    And I run the command "deploy" with arguments "--actual"
    When I verify the controller expecting an UnexpectedCommandError
    Then the verification error message should contain "env={'API_KEY': '<redacted>'}"
    And the verification error message should not contain "leaked-secret"

  Scenario: verification redacts segment-sensitive PWD environment values
    Given a CmdMox controller
    And the command "deploy" is mocked with args "--expected" returning "ok"
    And the command "deploy" requires env var "DB_PWD"="leaked-secret"
    When I replay the controller
    And I set environment variable "DB_PWD" to "leaked-secret"
    And I run the command "deploy" with arguments "--actual"
    When I verify the controller expecting an UnexpectedCommandError
    Then the verification error message should contain "env={'DB_PWD': '<redacted>'}"
    And the verification error message should not contain "leaked-secret"

  Scenario: verification redacts segment-sensitive KEY environment values
    Given a CmdMox controller
    And the command "deploy" is mocked with args "--expected" returning "ok"
    And the command "deploy" requires env var "GITHUB_KEY"="leaked-secret"
    When I replay the controller
    And I set environment variable "GITHUB_KEY" to "leaked-secret"
    And I run the command "deploy" with arguments "--actual"
    When I verify the controller expecting an UnexpectedCommandError
    Then the verification error message should contain "env={'GITHUB_KEY': '<redacted>'}"
    And the verification error message should not contain "leaked-secret"

  Scenario: environment conflicts mask sensitive invocation values
    Given a CmdMox controller
    And the command "deploy" is stubbed to return "ok"
    And the command "deploy" requires env var "DB_PWD"="expected-secret"
    When I replay the controller
    And I run the command "deploy" with env var "DB_PWD"="invocation-secret" expecting failure
    Then the stderr should contain "conflicting environment values: DB_PWD='<redacted>'"
    And the stderr should not contain "invocation-secret"
    And the stderr should not contain "expected-secret"

  Scenario: verification redacts sensitive arguments
    Given a CmdMox controller
    And the command "deploy" is mocked with args "--expected" returning "ok"
    When I replay the controller
    And I run the command "deploy" with arguments "--token s3cret-argument"
    When I verify the controller expecting an UnexpectedCommandError
    Then the verification error message should contain "deploy('--token', '<redacted>')"
    And the verification error message should not contain "s3cret-argument"

  Scenario: verification reports missing invocations
    Given a CmdMox controller
    And the command "sync" is mocked to return "ok" times 2
    When I replay the controller
    And I run the command "sync"
    When I verify the controller expecting an UnfulfilledExpectationError
    Then the verification error message should contain "Unfulfilled expectation."
    And the verification error message should contain "expected calls=2"
    And the verification error message should contain "Observed calls"

  Scenario: commands can be used in pipelines
    Given a CmdMox controller
    And the command "grep" is mocked with args "foo file.txt" returning "c a b"
    And the command "sort" is mocked with stdin "c a b" and args "-r" returning "c b a"
    When I replay the controller
    And I run the shell command "grep foo file.txt | sort -r"
    Then the output should be "c b a"
    When I verify the controller
    Then the journal should contain 1 invocation of "grep"
    And the journal should contain 1 invocation of "sort"

  Scenario: mismatched mock call is answered before deferred verification fails
    Given a CmdMox controller
    And the command "git" is mocked with args "status" returning "clean" any order
    When I replay the controller
    And I run the command "git" with arguments "push"
    Then the output should be "clean"
    And the exit code should be 0
    When I verify the controller expecting an UnexpectedCommandError
    Then the verification error message should contain "Unexpected command invocation."
    And the verification error message should contain "git('status')"
    And the verification error message should contain "git('push')"

  Scenario: fail-fast rejects a mismatched mock call at invocation time
    Given a CmdMox controller with fail-fast enabled
    And the command "git" is mocked with args "status" returning "clean" any order
    When I replay the controller
    And I run the command "git" with arguments "push" expecting failure
    Then the output should be empty
    And the exit code should be 1
    And the stderr should contain "No mock expectation matches: git push"
    When I verify the controller expecting an UnexpectedCommandError
    Then the verification error message should contain "git('status')"
    And the verification error message should contain "git('push')"
    And the verification error message should contain "arguments ['push'] != ['status']"

  Scenario: fail-fast rejection redacts sensitive arguments
    Given a CmdMox controller with fail-fast enabled
    And the command "deploy" is mocked with args "status" returning "ok"
    When I replay the controller
    And I run the command "deploy" with arguments "--token s3cret-failfast" expecting failure
    Then the exit code should be 1
    And the stderr should contain "No mock expectation matches: deploy --token <redacted>"
    And the stderr should not contain "s3cret-failfast"
    When I verify the controller expecting an UnexpectedCommandError
    Then the verification error message should contain "deploy('--token', '<redacted>')"
    And the verification error message should not contain "s3cret-failfast"

  Scenario: fail-fast mock still answers a matching call
    Given a CmdMox controller with fail-fast enabled
    And the command "git" is mocked with args "status" returning "clean" any order
    When I replay the controller
    And I run the command "git" with arguments "status"
    Then the output should be "clean"
    And the exit code should be 0
    When I verify the controller
    Then the journal should contain 1 invocation of "git"
