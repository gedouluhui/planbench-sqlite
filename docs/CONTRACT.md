# Evidence contract

## Runtime and inputs

Python 3.11 or newer is required for the native SQLite value-length limit and error codes. The bundled SQLite must implement and confirm `PRAGMA trusted_schema=OFF` (SQLite 3.31+); otherwise the experiment is refused. Optional SQLite functions may be missing from a particular build: a failed query remains an error, never an equivalent result.

Inputs are trusted local ordinary SQLite files and JSON case objects. This is not a hostile-file parser sandbox. The source path is opened with a percent-encoded `mode=ro` URI. SQLite backup supplies one committed snapshot, including WAL content; two or more fresh in-memory clones derive from that snapshot. Connections are always closed. SQLite can manage WAL shared-memory sidecars while reading. No user SQL is executed on the source connection.

The configuration accepts exactly `schema_version`, `title`, `database`, `baseline`, `candidate`, `comparison` and `limits`. `schema_version` must be integer 1, not a boolean. Baseline accepts SQL and a positional list of JSON scalar parameters. Candidate additionally accepts up to 32 ordinary index definitions, each with name, table and a list of 1–32 nongenerated columns. Existing table/column names must match exactly. Names are quoted; no expression or partial indexes, UNIQUE constraints, index deletion or arbitrary setup SQL are supported. Index names already present cause a blocked setup.

Text parameters may contain NUL because they are bound as data. SQL, paths, identifiers and titles may not. Nonfinite parameters, unknown fields and out-of-range numbers are invalid. The CLI rejects duplicate JSON keys, nonfinite constants and case files over 2 MB. The Python API consumes an already-parsed dict and cannot recover duplicate keys discarded by a caller's JSON parser.

## Result comparison

Both arms must complete. Column names and count must match, in order. Row values use a length-framed encoding with distinct NULL, INTEGER, REAL, TEXT and BLOB tags. Finite REAL values use `float.hex()`; this is representation-sensitive, including signed zero when SQLite preserves it. TEXT uses UTF-8, BLOB uses the original bytes. Nonfinite REAL and undecodable text are unsupported.

- `ordered`: exact encoded row sequence comparison.
- `multiset` (default): exact encoded-row multiplicity comparison using a Counter.

No checksums decide equality. SHA-256 fingerprints are diagnostic only and include duplicate rows. Multiset fingerprints sort encoded rows before hashing. Values exist only in bounded memory and are not written into the report.

A matching result proves neither query equivalence over other databases nor deterministic ordering. An index can change the rows chosen by unordered LIMIT, ordering among ties, floating-point aggregation order or group_concat order. These remain observable differences, not automatically tool bugs. No floating-point tolerance is applied.

## Difference evidence (v0.2)

The single-case report remains schema_version 1 with additive `difference`, `environment.tool_version` and `environment.comparison_contract` fields. Existing case JSON and exit codes remain compatible. `difference` is null for incomplete comparison, including diagnosis timeout.

Completed comparisons provide exact bag occurrence totals satisfying `matched + missing = baseline_rows` and `matched + extra = candidate_rows`. Missing means baseline minus candidate; extra is the reverse. Schema-only or order-only mismatch can have zero missing/extra counts. The equality predicate still decides the verdict from exact typed rows and schemas; the explanation is derived evidence, never a hash-based substitute.

Schema changes are indexed by column position, even when names repeat. Missing/extra examples reference the first occurrence of each excess row class in the original query order, not the sorted fingerprint order or a primary key. `count` is that class's excess multiplicity. Ordered `first_mismatch` includes changed column indices/type names, or `ABSENT` when a row/column does not exist; absence is not SQL NULL. Same types can have different values.

Examples and changed-column lists are capped at ten, with full total counts and explicit truncation. No raw row values, individual cell sizes or per-row fingerprints are exported. Existing whole-result hashes do not make a report anonymous. Diagnosis is checked against the comparison deadline before any final result is assigned.

## Suite contract (v0.2)

Manifest schema: integer `suite_version:1`, optional title, `timeout_seconds` finite in [0.01,600] (default30), and1–50 `cases` objects each containing exactly `id` and `case`. IDs are unique1–80 ASCII letters/digits/underscore/hyphen. Case-file aliases are rejected; separate cases may share a database. Paths resolve relative to the manifest. Each case is read once during preflight, then run from the prepared configuration. Case inputs use their own case-file directory for database paths.

All case paths and identifiable database/sidecar paths are protected before queries/output. Invalid JSON or invalid case structure is retained as an item error. Per-input2MB and cumulative16MB limits count actual bytes read; exceeding an input byte budget aborts the whole preflight so a partial protection inventory cannot publish files. Unparseable or unreadable JSON cannot identify a database reference and is reported as such; this is not protection against an adversary changing files during execution.

`load_suite(path)` returns a prepared `SuitePlan`; `run_suite(plan)` returns a dict with kind `suite`, schema_version1, all ordered items, counts and notes. Execution states are complete, error, timeout or not_run. Each item has a result status equivalent/different/inconclusive. Invalid input, unrun/timeout or blocked query has precedence over differences; no input disappears. Empty item lists cannot pass. There is no expected-failure field or average score. Suite HTML recomputes the worst status from item records.

Each case takes its own snapshot. The execution deadline starts at run_suite and limits the effective per-phase timeout by remaining time. Each case runs through `run_experiment_hard` in a fresh spawned worker, with the remaining suite time as its outer deadline. A case returning after the deadline is marked timeout with its report discarded, and later valid cases are not_run. Invalid preflight items remain error. Preflight itself is separately byte-bounded, not subject to a hard elapsed-time watchdog. All native operation and memory limitations of the single-case engine still apply.

## Lab contract (Unreleased)

`run_lab(config, base_dir=...)` accepts integer `schema_version:1`, a database path, one SQL query, positional JSON scalar parameters, `comparison`, limits, and an `indexes` list of zero to 32 recipe objects. Each recipe has the same `name`, `table` and `columns` shape as a single-case candidate index. Shared input validation is identical; an invalid recipe is retained as a blocked arm instead of discarding other recipes. More than 32 recipes is invalid input.

The lab opens one read-only source, takes one backup snapshot, and creates a fresh clone for the baseline and for every recipe. Candidate indexes never leak between arms or into the source. Each completed candidate is compared to the baseline with the same exact typed row, schema, multiplicity and order contract as `compare`; hashes never decide equality. If the baseline is incomplete, every candidate is inconclusive even if its own query completed.

The schema-1 `kind:"lab"` report contains one ordered baseline arm followed by `index-01` through `index-32` as supplied. Every arm records its recipe, execution state, correctness outcome, reason, raw plan fields, bounded counters and difference evidence. Candidate counts and the top-level status are derived from the complete ledger: any incomplete candidate makes the lab inconclusive; otherwise any difference makes it different; only all completed matches make it equivalent. A zero-recipe lab still requires a complete baseline. No elapsed-time ranking, winner or automatic recommendation is produced.

`run_lab_hard` uses the same spawned-worker deadline, bounded framing and fail-closed IPC validation as `run_experiment_hard`. Lab IPC validation checks exact report/arm keys, stable IDs, complete accounting, counts, worst-outcome status, recipe validity for completed arms, snapshot presence for completed evidence, and the existing typed difference invariants.

`write_lab_suite` writes one standard schema-1 case per recipe and a `suite_version:1` manifest into a new directory. Invalid recipes remain invalid cases so the suite ledger still accounts for them. Case database paths are relative to the generated directory. The reusable suite takes an independent snapshot per case and therefore does not claim the lab's common-snapshot evidence.

The CLI syntax is `planbench-sqlite lab DATABASE QUERY [--param JSON ...] [--index JSON ...] [--comparison multiset|ordered] [--cases-dir NEW_DIR]`. Parameters are bound in repeat order and omitted from reports. Malformed recipe JSON is represented as a blocked candidate; malformed parameters remain invalid lab input. Exit codes remain 0 equivalent, 1 different and 2 inconclusive/invalid input/output.

## SQL boundary

The deny-by-default authorizer is installed before preparing both EXPLAIN QUERY PLAN and the actual query. It remains active during fetching. It permits SELECT/recursive SELECT, reads of known main-database ordinary tables/views/schema objects, and an explicit set of built-in functions. Unknown actions and functions return SQLITE_DENY, never SQLITE_IGNORE. Implicit virtual modules such as json_each, dbstat and pragma_* are not admitted simply because they were absent from the schema preflight.

The canonical function list is `ALLOWED_FUNCTIONS` in [engine.py](../src/planbench_sqlite/engine.py). It includes common aggregates, text functions and window functions; inclusion does not promise availability in every SQLite build or order-invariant results. random, time/environment-dependent functions, extension loading and user-defined functions are not supported. The tool never registers functions or loads extensions. Virtual/shadow tables cause source rejection.

These controls are defense in depth for a restricted experiment, not protection from a malicious SQLite native file or a guaranteed process resource sandbox.

## Budgets and observations

Defaults:

| Setting | Default |
|---|---:|
| max_rows | 100000 |
| max_result_bytes | 33554432 |
| max_progress_calls | 2000000 |
| timeout_seconds | 5.0 |
| max_database_bytes | 67108864 |

Exact ranges are enforced by `MAX_LIMITS` in [engine_config.py](../src/planbench_sqlite/engine_config.py). All limits have hard configuration ceilings, but they do not constitute a hard process-RSS limit.

Snapshot and clone operations each consume a separate backup-progress callback budget, where a callback covers up to 64 copied pages. Index creation, plan preparation and query execution use their own SQLite progress callback budgets with interval 1. These are different units; backup counters are never mixed into the query callback ratio. The size limit also constrains candidate index growth through SQLite's page quota. Runtime result cells are capped with Connection.setlimit; very small requested encoded-result budgets use a 1024-byte native cell-limit floor while retaining the exact smaller Python encoded-result limit.

Time inside `run_experiment` is checked at cooperative boundaries, after result fingerprinting and before final comparison is declared. A native operation or Python sort/comparison can overrun that internal deadline until it returns. This trusted in-process API is not a hard bound or sandbox.

`run_experiment_hard(config, base_dir=..., timeout_seconds=...)` validates before spawning and runs the same snapshot/index/query/comparison pipeline in a fresh `multiprocessing` spawn worker. Its finite outer timeout is in [0.001,600]. Deadlines below 0.1 seconds fail closed without spawning because synchronous process creation cannot itself be interrupted. Context, pipe and process construction are inside managed cleanup. Startup observation, bounded JSON IPC, termination and reaping share the outer deadline; part is reserved for shutdown.

The worker sends one explicit four-byte big-endian length frame followed by UTF-8 JSON, with a body of at most 4 MiB. The parent checks the declared size before allocating the body, uses bounded nonblocking reads on POSIX and deadline-bounded overlapped reads for Windows `PipeConnection` handles, and rechecks the deadline on every poll/read. Truncated, oversized, trailing, duplicate-key, nonfinite-JSON or malformed frames are rejected. A report is accepted only after the worker has exited and before the deadline.

IPC validation requires the exact schema-1 top-level, arm, equality, source, environment, limits, plan and difference keys and types. `schema_version` is integer 1, never boolean. Equivalent/different conclusions require two complete arms, comparable equality, matching booleans/reason, valid fingerprints and internally consistent difference/progress totals. Inconclusive evidence cannot claim equivalence or carry completed difference evidence. Incomplete arms have no completed fingerprint. Expiry, early exit, malformed IPC, startup/construction failure or cleanup failure returns schema-1 `inconclusive` with both incomplete arms `limit`, null fingerprints/difference and incomparable equality. An unknown snapshot size remains null. No worker traceback or raw SQLite exception text is exported.

Shutdown terminates first, then uses bounded kill escalation and reaping. If kill succeeds but the OS still has not reaped a pathological child, one final blocking join is allowed outside real-time guarantees; a worker that remains live produces sanitized cleanup-failure evidence and is never silently closed. Process scheduling, startup and kernel I/O are not real-time guarantees.

The CLI `compare` uses the case's `limits.timeout_seconds` as this outer deadline; `suite` uses the remaining suite deadline for each case; `lab` uses its `--timeout` for the complete multi-arm worker. The worker retains the same read-only allowlist and cooperative internal limits. Process scheduling, startup and kernel I/O are not real-time guarantees, and the watchdog is not a memory or security sandbox.

Query elapsed time includes instrumentation, row conversion, encoding and fingerprinting. Equality has a separate cooperative deadline inside the worker. Snapshot/index/plan setup time is not included in the query time field. No machine-independent throughput or speedup is reported.

`progress_calls` counts actual callbacks observed by the tool, not exact VM instructions. SQLite describes the interval as approximate, and recent versions can invoke callbacks during preparation. Only an equivalent result may carry candidate/baseline callback ratio. Raw plan fields are diagnostic data tied to the reported SQLite version; they are not a stable string-scoring format.

`max_result_bytes` limits encoded payload, not all Python list/Counter overhead. SQLite can allocate temporary working memory. Do not use this tool to execute adversarial resource-exhaustion queries.

## Reports and errors

Top-level status is `equivalent`, `different` or `inconclusive`. Per-arm status is `complete`, `blocked`, `limit` or `error`. Single-case reports retain their existing schema; suite and lab reports add `kind` while preserving the same status vocabulary. A failed arm may retain partial counters but never a completed result fingerprint. Invalid configuration raises ValueError in the API; CLI input/output problems exit 2.

No raw result values, bound parameters, absolute source paths or original SQLite error strings enter reports. SQL, embedded literals, identifiers and the source basename do. Inspect those before sharing. JSON/HTML publication stages every output and reserves every backup before publishing any destination. Fixed per-user OS-backed locks guard each canonical destination, existing inode identity and the destination pair; lock slots form a fixed-size cache and are released by the OS if a writer dies. Overlapping cooperating writers fail closed rather than overlap. Backup names are exclusively reserved, collision-checked and use unambiguous short components.

The destination inode is recorded before publication and revalidated before every replacement and immediately before rollback. A newly linked output is marked published before its staging name is removed. Rollback never unlinks or restores over a different inode. Ordinary failures restore originals byte-for-byte or remove newly published files in reverse order. Post-commit staging/backup cleanup is best-effort and cannot turn committed outputs into a failed run. If rollback fails it retains clearly named `*.planbench-recovery-*.bak` files when available and raises `PublicationRollbackError`; the CLI exits 2. Exclusive publication requires hard-link support; forced publication uses atomic replacement of individual reviewed report destinations. These guarantees cover cooperating writers and ordinary failures, not hostile guard-bypassing writers or crash atomicity across two filesystem names.

HTML is fully escaped and script-free. Its displayed equivalent/different state additionally requires completed arms and consistent equality flags. Malformed external report dictionaries are not a substitute for calling the engine; report schema validation beyond generated data is not a public import feature.

## Primary references

- [SQLite progress handler](https://www.sqlite.org/c3ref/progress_handler.html): approximate intervals, preparation callbacks and cooperative interruption.
- [EXPLAIN QUERY PLAN](https://www.sqlite.org/eqp.html): four raw columns and unstable display format.
- [SQLite authorizer](https://www.sqlite.org/c3ref/set_authorizer.html): authorization at statement preparation.
- [SQLite security guidance](https://www.sqlite.org/security.html): trusted_schema and additional application responsibilities.
- [SQLite WAL read-only behavior](https://www.sqlite.org/wal.html#read_only_databases).
- [Python sqlite3](https://docs.python.org/3/library/sqlite3.html): backup, setlimit and connection lifetime.
- [SELECT ordering](https://www.sqlite.org/lang_select.html#the_order_by_clause) and [aggregate semantics](https://www.sqlite.org/lang_aggfunc.html).
