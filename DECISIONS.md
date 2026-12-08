# Decisions

Each entry: what was chosen, why, and what was rejected.

## Workflow architecture

### Six attempts so a third crash stays on the primary

An answerable question fails at most twice (`faults.py`: dead, or the first one or two attempts). Temporal counts a crash as a timed-out attempt, so the attempt that would have returned the recorded answer moves to the next number. Two crashes fit in five attempts (2 failures + 2 lost + 1 answer). A third lost answer needs a sixth, which is `RunConfig.max_attempts`. The recorded-answer replay drops those lost answers the same way and still keeps the primary's row. Rejected: a cap of 5, which sends that question to the fallback, and retrying timeouts without a cap, which would never give up on a planned hang.

### Worst-case reservation vs at-least-once provider billing

`Budget` reserves `max_prompt_tokens * input_price + max_tokens * output_price` at the dearer (fallback) provider before scheduling a question (`budget.py`), then settles to actual cost when the result returns. That keeps `summary.spent` strictly within `limit` even with `in_flight > 1`. Because Temporal executes activities at least once, a worker killed between receiving an upstream LLM answer and reporting it to Temporal triggers a retry (`11` ledger rows for `10` questions in `test_crash.py`). `store.billed_cost` tracks total attempt-level spend in the `calls` ledger, and `RunConfig(cache_answers=True)` writes responses to `cached_answers` inside the activity before returning so retries read the cached answer instead of double-billing an external API. Rejected: deduplicating only at `save_result`, which protects result counts (`summary.spent`) without bounding upstream API calls on retry.

### Replay determinism with `workflow.patched` and static import contracts

Workflow code must replay identically against stored event histories (`workflow.py`), so changing the budget reservation rule between v1.0 and v1.1 uses `workflow.patched("reserve-worst-case")`: existing histories without the marker replay the v1.0 rule without `NondeterminismError`, while new runs record the marker (`test_versioning.py`). `import-linter` enforces statically in CI that `budget` and `shared` never import `store`, `activities`, `worker`, `sqlite3` or `subprocess`.

### One-time WAL initialization and SQLite concurrency

`store.connect` initializes `PRAGMA journal_mode=WAL` and `SCHEMA` once per resolved database path per process rather than calling `executescript(SCHEMA)` on every read or write, avoiding repeated implicit commits and schema locks while `harness.py` polls progress at 50 Hz alongside concurrent worker writes.

### History size and why 1,034 questions fit one workflow run

Each question adds ~12 history events (`12,535` events for 1,034 questions), well under Temporal's 51,200-event limit (~4,200 questions). Above ~2,000–3,000 questions, `EvalWorkflow` should checkpoint `(next_question_id, summary, budget.spent)` via `workflow.continue_as_new` and fold `save_result` into `ask_provider` to halve event count per question.

## Checks and CI

### pre-commit runs the checks

One file, `.pre-commit-config.yaml`, lists every check with a pinned version. The same hooks run locally before each commit and in CI on every push (job `pre-commit` in `.github/workflows/ci.yml`), so a check cannot pass in one place and fail in the other. Rejected: a Makefile or a script, which runs only when someone remembers it, and pre-commit.ci, which needs a GitHub App with write access to the repository.

### Basic file checks (pre-commit-hooks)

`check-yaml` and `check-toml` stop config files that would not parse, `check-merge-conflict` stops leftover conflict markers, `check-added-large-files` stops a file over 500 kB from being committed by accident, and two fixers remove trailing spaces and add the final newline, so diffs show only real changes. No hook touches `data/`: those files are written by code and must stay byte for byte as it wrote them.

### ruff check and ruff format

One fast tool for lint, import order and formatting. It used to run as a step of the test job; now it runs once, in the pre-commit job, at the same version (0.17.6) as in `requirements-dev.txt`. Rejected: flake8, isort and black, three tools for what ruff does alone.

### Static analysis: mypy --strict, vulture, import-linter and deptry

`mypy --strict` checks every module in `resumable_eval/`, `vulture` checks for dead code (ignoring Temporal's `@workflow.*` and `@activity.*` reflection entry points), `import-linter` enforces both the deterministic workflow sandbox boundary and the eight-layer internal dependency graph, and `deptry` checks declared dependencies against `pyproject.toml`.

### typos

Finds misspelled words in code, comments and the README. It knows a list of common misspellings and flags nothing else, so most names and units pass. It only reports: a German word or a name that looks like a misspelling would otherwise be "corrected" in place. Rejected: codespell, which does the same with a longer list of exceptions to keep.

### actionlint

Checks the workflow files before they are pushed: syntax, `${{ }}` expressions, the inputs of known actions, and every `run:` script through ShellCheck where ShellCheck is installed (as on GitHub's runners). Rejected: finding these errors only when a run fails.

### zizmor

Security checks for the workflows: actions not pinned to a commit, the checkout token left in the workspace, permissions wider than needed, values from outside pasted into shell commands. Rejected: reviewing workflows by eye only; zizmor knows the attacks that have hit real projects and runs on every change.

### gitleaks

Stops a commit that contains a key, a token or a password. Before a commit it reads what is staged; in CI, where nothing is staged, the step "No secret in any commit" reads the whole history (hence `fetch-depth: 0`). GitHub's secret scanning and push protection are on as well, but they act only when a commit reaches GitHub; gitleaks stops it before it leaves the machine. Rejected: the gitleaks GitHub Action, a second copy of the same tool with a version of its own to keep up to date.

### Coverage in the run summary

The tests run under coverage.py (`coverage run -m pytest`, with branch coverage), and `coverage report --format=markdown` writes the table into the run summary, so every run shows what the tests reach. Coverage counts the package `resumable_eval/` in the test process; the workers that the crash tests start and kill run in processes of their own and are not counted. The floor `fail_under = 70` in `pyproject.toml` fails the run when coverage drops: 73.8 % on 29 Nov 2026, rounded down to the multiple of 5 at least one point below, so that a small difference between Linux and Windows runs cannot fail it. Rejected: Codecov, a third-party app with a token; coverage comments on pull requests, which need a bot with write access; pytest-cov, a plugin for what one more command does.

### pip-audit

`.github/workflows/pip-audit.yml` installs the packages the way CI installs them for the tests and checks every installed package, the dependencies of the dependencies included, against the Python advisory database: on pull requests, on pushes to `main` and every Monday, because new advisories appear without any change here. Packages it cannot check are listed as skipped: the project itself, installed in editable mode. Rejected: Dependabot alerts alone, which see only the packages named in the requirement files, and `pypa/gh-action-pip-audit`, a wrapper around the same tool whose last release is from August 2024.

### Actions pinned to commit SHAs

A tag such as `v7` can be moved to other code; a commit SHA cannot. The version stays as a comment, and Dependabot updates both. Every checkout sets `persist-credentials: false`, because no job pushes, and the token of every job may only read the repository (`contents: read`); only the CodeQL job may also write its findings (`security-events: write`). Rejected: tags, which trust the action's owner and everyone who can push to it.

### Dependabot

Once a week, one grouped pull request per ecosystem: GitHub Actions, the pre-commit hooks and pip (`pyproject.toml`). A release is proposed only when it is seven days old, so a broken or hijacked release is usually withdrawn before it gets here. `pyproject.toml` pins the Temporal SDK (`temporalio`) that the CI runs cited in the README used. Its pull requests are never merged automatically: a bump of that pin needs a new run first, and is merged together with the README numbers of that run or closed. Rejected: Renovate, which needs an app, and updating by hand, which does not happen.

### CodeQL

GitHub's code scanning for the Python code: injection, path traversal, unsafe deserialisation, weak cryptography. It runs on pushes to `main` and on pull requests, and its findings appear under Security > Code scanning. Rejected: Bandit, which looks at one statement at a time, while CodeQL follows a value from where it enters to where it is used.

### CONTRIBUTING.md

The contributor guide (setup, checks, layout, rules for every change) is `CONTRIBUTING.md`, the file GitHub links when someone opens an issue or a pull request. Rejected: rules spread over the README, where nobody looks for them before a change.
