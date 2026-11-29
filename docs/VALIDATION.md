# Validation

## Scope and environment

The release gate covers real SQLite execution, spawned-worker cancellation, fail-closed reports, paired-output rollback, installed-wheel imports and offline demo/suite execution. A configured CI matrix is not evidence that unrun jobs passed.

The recorded local environment is Windows x64, Python 3.12.3, SQLite 3.49.1, build 1.5.0, setuptools 78.1.0 and wheel 0.45.1. Build requirements and the CI install command use those exact tool versions.

## Test-first evidence

- Baseline `117479d`: 80 discovered tests passed with no skips.
- `tests/test_hard_watchdog.py` was added before the API. Red: 5 tests ran with 2 failures and 3 errors because `planbench_sqlite.watchdog` was absent. Green after implementation: 9 passed, including the later pre-spawn minimum-deadline, bounded shutdown, kill-escalation and real-worker reap regressions.
- `tests/test_publication_failure.py` was added before transactional publication. Red: 3 tests ran with 3 failures showing a replaced first file, a leaked newly created first file, and no recovery error. Green after implementation: 4 passed, including retained recovery evidence when rollback itself fails.
- Suite hard-path integration red: 13 tests ran with 2 errors because `suite.run_experiment_hard` was absent. Green: 13 passed.
- CLI hard-path integration red: 1 test errored because `cli.run_experiment_hard` was absent. Green CLI module: 10 passed.
- Guard-cache and lock hardening from `origin/main` `952cbfe` was test-first. On Linux/Python 3.11, the original implementation ran 24 publication tests with 9 failing assertions: both precreated 0777 directory levels, a symlinked guard ancestor, simulated foreign ownership of the guard root and opened lock, a symlinked lock, a 0666 lock, opened-lock identity mismatch and a named-pipe lock were accepted. The hardened implementation passed all 24 with no skips, including concurrent spawned-process publication. Windows/Python 3.12.3 red was 24 tests with 3 failures and 5 platform skips; green was 24 tests with the same 5 skips. The full hardened suite passed 132 tests on Windows with 5 POSIX-only skips and on Linux with 3 Windows-only skips.
- Windows ownership/DACL hardening was completed after independent review. Real native tests create protected private directories, verify current-user ownership and safe ACEs, reject precreated directories and locks granting Everyone write access, and confirm an open guard directory cannot be renamed during publication. Deterministic descriptor tests reject foreign owners, null/unprotected DACLs, explicit deny/unknown ACEs, malformed/truncated ACEs and untrusted write rights. The versioned Windows cache lives under private `%LOCALAPPDATA%\\PlanBenchSQLite` rather than shared `%TEMP%`; elevated-runner owner aliases are accepted only with the same strict DACL checks. Final focused result before the private-base adjustment: 29 tests, 24 passed and 5 POSIX-only skips; full Windows suite: 137 tests with the same 5 skips.

The watchdog tests use a real recursive SQLite query with a 0.75-second outer deadline and a generous five-second elapsed assertion. They also cover deterministic early exit, startup failure, pre-spawn validation, live-worker rejection, bounded shutdown/kill escalation, a real timed-out worker with a non-null exit code before return, and successful equivalence. A deterministic-clock regression first failed with a zero-second post-kill join budget; the fix splits the reserved shutdown budget between terminate and kill and reserves a meaningful final reap wait. Publication tests inject failure only at the second destination for both forced replacement and exclusive creation, verify byte-for-byte restoration/removal and no leaked transaction files, and verify named recovery retention when rollback itself fails.

The 0.2.1 source gate ran **123 tests with no failures or skips** on Windows/Python 3.12.3. It adds strict schema/column consistency, delayed trailing-frame rejection, EOF discrimination, endpoint-close interruption cleanup, publication-bookkeeping interruption recovery, CLI recovery paths, real native-timeout CLI/suite integrations, cleanup-interrupt kill escalation, valid ordered schema-plus-row differences and exact schema/example completeness checks. A fresh external virtual environment installed the final wheel and independently ran **123 tests in 24.633 seconds with no failures or skips**. The older 0.2.0 counts below are historical.

The 0.2.0 local discovered suite ran 94 tests in 19.383 seconds with no failures or skips. A clean virtual environment then installed that wheel and independently ran the same 94 tests under `python -I` in 17.820 seconds, also with no failures or skips. Imported package paths resolved only to that environment's `site-packages`. From outside the checkout, the installed demo reported an equivalent 20-row comparison, and the installed clean suite reported one equivalent case with both JSON and HTML outputs.

The current source archive contained 51 files and 11 valid relative document links. All nine named mutations were caught, and the mutation tool confirmed the real source remained unchanged. Documentation validation passed for eight files and nine local links. Python compilation, workflow YAML parsing, immutable Action SHA checks and `git diff --check` passed.

Local archive verification explicitly selects the current 0.2.1 archive; older ignored files under `dist/` are not release evidence, and clean CI contains only the newly built current archive.

## Reproducible release gate

Run from the repository root:

```sh
PYTHONPATH=src PYTHONUTF8=1 python -B -m unittest discover -s tests -v
python scripts/check_docs.py
python -m compileall -q src tests scripts
python -m pip install build==1.5.0 setuptools==78.1.0 wheel==0.45.1
python -m build
python scripts/check_dist.py dist/planbench_sqlite-0.2.1.tar.gz
python scripts/mutation_check.py
git diff --check
```

Install the built wheel into a clean temporary target or virtual environment. From outside the checkout, use `python -I -m unittest discover -s <checkout>/tests -v`, `python -I -m planbench_sqlite demo --out <new-directory>`, and the generated clean suite with both JSON and HTML outputs. Confirm imported module paths point to the installation target, not the checkout.

YAML parsing must succeed, and every external `uses:` value must match `^[0-9a-f]{40}$`. The workflow retains its selected Action majors and resolves them through the GitHub API:

| Action | Selected tag | Resolved commit |
|---|---|---|
| `actions/checkout` | `v7.0.1` | `3d3c42e5aac5ba805825da76410c181273ba90b1` |
| `actions/setup-python` | `v7.1.0` | `6d4fd22b20465ccc0f7354476588e8df7c9ca0e0` |

## Boundaries

The hard watchdog covers worker startup observation, IPC and shutdown, but OS scheduling and kernel I/O are not real-time guarantees. It is not a hard RSS cap or a hostile-input sandbox. The in-process `run_experiment` API remains cooperative. Suite input preflight is separately byte-bounded and outside per-case execution. Output transactionality covers ordinary failures, not crash atomicity across two filesystem names.
