# Assistant Instructions

## Code Style and Structure

- **Code is for humans.** Write your code with clarity and empathy—assume a
  tired teammate will need to debug it at 3 a.m.
- **Comment *why*, not *what*.** Explain assumptions, edge cases, trade-offs, or
  complexity. Don't echo the obvious.
- **Clarity over cleverness.** Be concise, but favour explicit over terse or
  obscure idioms. Prefer code that's easy to follow.
- **Use functions and composition.** Avoid repetition by extracting reusable
  logic. Prefer generators or comprehensions to imperative repetition when
  readable.
- **Name things precisely.** Use clear, descriptive variable and function names.
  For booleans, prefer names with `is`, `has`, or `should`.
- **Structure logically.** Each file should encapsulate a coherent module. Group
  related code (e.g., models + utilities + fixtures) close together.
- **Group by feature, not layer.** Colocate views, logic, fixtures, and helpers
  related to a domain concept rather than splitting by type.
- **Document public APIs comprehensively.** Public functions, classes, and
  methods must have comprehensive NumPy-style docstrings, including clear
  examples that demonstrate usage and outcome where appropriate.
- **Keep private helper docstrings concise.** Prefer single-line docstrings for
  private helpers. When a private helper needs an explanatory paragraph,
  inspect whether that need exposes conflated responsibilities, an unclear
  command/query boundary, or another CQRS or cohesion failure:
  - Split the helper when it performs distinct query and command
    responsibilities or combines unrelated concerns.
  - Extract a focused helper when doing so makes the invariant or boundary
    local and simpler.
  - Keep the helper intact when its responsibility is cohesive and the
    explanation documents an unavoidable local constraint; retain the
    paragraph in that case.
- **Structure private helper docstrings selectively.** Use structured
  NumPy-style sections for private helpers only when they describe non-obvious
  behaviour.
- **Keep test documentation meaningful.** Test documentation should omit
  examples that only restate the test logic.

## Documentation Maintenance

- **Reference:** Use the markdown files within the `docs/` directory as a
  knowledge base and source of truth for project requirements, dependency
  choices, and architectural decisions.
- **Update:** When new decisions are made, requirements change, libraries are
  added/removed, or architectural patterns evolve, **proactively update** the
  relevant file(s) in the `docs/` directory to reflect the latest state. Ensure
  the documentation remains accurate and current.

## Guidelines for Code Changes & Testing

When implementing changes, adhere to the following testing procedures:

- **New Functionality:**
  - Implement unit tests covering all new code units (functions, components,
    classes). Implement tests **before** implementing the unit.
  - Implement behavioural tests that verify the end-to-end behaviour of the new
    feature from a user interaction perspective.
  - Ensure both unit and behavioural tests pass before considering the
    functionality complete.
- **Bug Fixes:**
  - Before fixing the bug, write a new test (unit or behavioural, whichever is
    most appropriate) that specifically targets and reproduces the bug. This
    test should initially fail.
  - Implement the bug fix.
  - Verify that the new test now passes, along with all existing tests.
- **Modifying Existing Functionality:**
  - Identify the existing behavioural and unit tests relevant to the
    functionality being changed.
  - **First, modify the tests** to reflect the new requirements or behaviour.
  - Run the tests; they should now fail.
  - Implement the code changes to the functionality.
  - Verify that the modified tests (and all other existing tests) now pass.
- **Refactoring:**
  - Identify or create a behavioural test that covers the functionality being
    refactored. Ensure this test passes **before** starting the refactor.
  - Perform the refactoring (e.g., extracting logic into a new unit).
  - If new units are created (e.g., a new function or component), add unit tests
    for these extracted units.
  - After the refactor, ensure the original behavioural test **still passes**
    without modification. Also ensure any new unit tests pass.

## Change Quality & Committing

- **Atomicity:** Aim for small, focused, atomic changes. Each change (and
  subsequent commit) should represent a single logical unit of work. **Quality
  Gates:** Before considering a change complete or proposing a commit, ensure
  it meets the following criteria:

  - For Python files:

    - **Testing:** Passes all relevant unit and behavioural tests according to
      the guidelines above (`make test`).
    - **Linting:** Passes the complete `make lint` pipeline, including the
      fourth Python lint tier, the blocking Skylos production dead-code scan,
      and the fifth, the blocking nose code-duplication gate.
      Investigate every Skylos finding and remove genuine dead code. For a
      verified false positive, first model an implicit runtime caller with a
      precise, typed entry-point rule in
      `[[tool.skylos.dead_code.entrypoints]]`; use `type = "method"` for
      methods and include the fully qualified symbol and a caller-specific
      reason. Only when an entry-point rule cannot describe the boundary may a
      documented allow-list exception be added with
      `make skylos-allow SYMBOL=handler REASON="Loaded by plugin registry"`.
      The installed `df12-skylos allow` command requires both variables to
      contain non-whitespace values and serializes the whitelist
      read-modify-write through the ignored, repository-local
      `.pyproject.toml.df12.lock`. Retain the same caller-specific reason in
      `[tool.skylos.whitelist.documented]` in `pyproject.toml`.
    - **Duplication:** Passes the nose gate (`make duplication`). Fix genuine
      duplication at its source. Where duplication is intentional, record a
      reasoned exception with
      `make duplication-allow FIRST='path[::name]' [SECOND='path[::name]'] REASON='...'`,
      covering every location in the family and never keying on line numbers or
      detector identifiers. The gate adjudicates only the highest-ranked
      families, so absence from a report is not proof that duplication has
      gone; confirm stale exceptions against the source before removing them.
      The gate is the installed `df12-duplication` command and is POSIX-only.
    - **Formatting:** Adheres to formatting standards (`make check-fmt`,
      formatting can be applied by running `make fmt`).
    - **Typechecking:** Passes type checking (`make typecheck`).

  - For Markdown files (`.md` only):

    - **Linting:** Passes lint checks (`make markdownlint`, formatting can be
      applied by running `make fmt`).
    - **Spelling:** Passes the en-GB-oxendict `typos` gate included in
      `make markdownlint` and `make lint`.
    - **Mermaid diagrams:** Passes validation using nixie (`make nixie`)

- **Committing:**

  - Only changes that meet all the quality gates above should be committed.
  - Write clear, descriptive commit messages summarizing the change, following
    these formatting guidelines:
    - **Imperative Mood:** Use the imperative mood in the subject line (e.g.,
      "Fix bug", "Add feature" instead of "Fixed bug", "Added feature").
    - **Subject Line:** The first line should be a concise summary of the change
      (ideally 50 characters or fewer).
    - **Body:** Separate the subject from the body with a blank line. Subsequent
      lines should explain the *what* and *why* of the change in more detail,
      including rationale, goals, and scope. Wrap the body at 72 characters.
    - **Formatting:** Use Markdown for any formatted text (like bullet points or
      code snippets) within the commit message body.
  - Do not commit changes that fail any of the quality gates.

## Refactoring Heuristics & Workflow

- **Recognizing Refactoring Needs:** Regularly assess the codebase for potential
  refactoring opportunities. Consider refactoring when you observe:
  - **Long Methods/Functions:** Functions or methods that are excessively long
    or try to do too many things.
  - **Duplicated Code:** Identical or very similar code blocks appearing in
    multiple places.
  - **Complex Conditionals:** Deeply nested or overly complex `if`/`else` or
    `switch` statements (high cyclomatic complexity).
  - **Large Code Blocks for Single Values:** Significant chunks of logic
    dedicated solely to calculating or deriving a single value.
  - **Primitive Obsession / Data Clumps:** Groups of simple variables (strings,
    numbers, booleans) that are frequently passed around together, often
    indicating a missing class or object structure.
  - **Excessive Parameters:** Functions or methods requiring a very long list of
    parameters.
  - **Feature Envy:** Methods that seem more interested in the data of another
    class/object than their own.
  - **Shotgun Surgery:** A single change requiring small modifications in many
    different classes or functions.
- **Post-Commit Review:** After committing a functional change or bug fix (that
  meets all quality gates), review the changed code and surrounding areas using
  the heuristics above.
- **Separate Atomic Refactors:** If refactoring is deemed necessary:
  - Perform the refactoring as a **separate, atomic commit** *after* the
    functional change commit.
  - Ensure the refactoring adheres to the testing guidelines (behavioural tests
    pass before and after, unit tests added for new units).
  - Ensure the refactoring commit itself passes all quality gates.

## Command execution

Real commands run through the pinned Cuprum release. The one launch lives in
`cmd_mox/_cuprum_execution.py` and is reached from
`cmd_mox.command_runner.execute_command` on the passthrough path.

- **Import Cuprum lazily.** Cuprum's import costs several hundred milliseconds
  in a fresh interpreter and the shim is a one-shot process, so a module-level
  import would tax every mocked interaction. `test_import_is_deferred` pins the
  deferral.
- **Keep the exception translation in `execute_command`.** Cuprum raises
  builtin `FileNotFoundError` and `PermissionError`, and its `TimeoutExpired`
  subclasses `TimeoutError`; the shim's `127`/`126`/`124` contract is applied
  there, not in the Cuprum module.
- **Do not migrate a launch that tests the operating-system boundary.** Real
  process tests, reader-facing examples, and `scripts/uv_gate.py` stay on the
  standard library on purpose.
- **Read the assessment first.** `docs/cuprum-adoption-assessment.md`
  classifies every execution site and states why each retained mechanism is
  kept.

## Python Development Guidelines

For Python development, refer to the detailed guidelines in the `.rules/`
directory:

- [Python Code Style Guidelines](.rules/python-00.md) - Core Python 3.12 style
  conventions
- [Python Context Managers](.rules/python-context-managers.md) - Best practices
  for context managers
- [Python Exception Design](.rules/python-exception-design-raising-handling-and-logging.md)
  - Exception design, raising, handling, and logging
- [Python Generators](.rules/python-generators.md) - Generator and iterator
  patterns
- [Python Project Configuration](.rules/python-pyproject.md) - pyproject.toml
  and packaging
- [Python Return Patterns](.rules/python-return.md) - Function return
  conventions
- [Python Typing](.rules/python-typing.md) - Type annotation best practices

<!-- typos-config-builder:agents-md:start -->

## Spelling

- `make spelling` runs the pinned `typos-config-builder gate`, which
  regenerates `typos.toml` from the shared en-GB-oxendict dictionary and
  `typos.local.toml`, then checks spelling and the shared phrase corrections.
- `typos.toml` is generated: never edit it by hand. Put narrow
  repository-specific exceptions in `typos.local.toml`, as exact or full-line
  patterns rather than bare accepted words.
- When `make spelling` changes `typos.toml`, commit the regenerated file. If
  the change is unrelated to your work, commit it in a separate base pull
  request and stack your branch on it, so each review diff stays focused.

<!-- typos-config-builder:agents-md:end -->
