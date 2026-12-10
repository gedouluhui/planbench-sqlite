# PlanBench SQLite

[![CI](https://github.com/gedouluhui/planbench-sqlite/actions/workflows/ci.yml/badge.svg)](https://github.com/gedouluhui/planbench-sqlite/actions/workflows/ci.yml)
[![Release](https://img.shields.io/github/v/tag/gedouluhui/planbench-sqlite?label=release&sort=semver)](https://github.com/gedouluhui/planbench-sqlite/releases)
[![Python](https://img.shields.io/badge/python-3.11%2B-blue)](https://github.com/gedouluhui/planbench-sqlite/blob/main/pyproject.toml)
[![License](https://img.shields.io/github/license/gedouluhui/planbench-sqlite)](LICENSE)
[![OpenSSF Scorecard](https://api.securityscorecards.dev/projects/github.com/gedouluhui/planbench-sqlite/badge)](https://securityscorecards.dev/viewer/?uri=github.com/gedouluhui/planbench-sqlite)


![Recorded terminal session](docs/assets/demo.svg)

*The demo runs two arms against the same SQLite snapshot: typed rows agree, and the candidate spends 133 progress callbacks where the baseline spends 60069. `compare` then exits 1 on the case whose rows genuinely differ. Paths shortened; every other character is the recorded output. Raw transcript: [docs/assets/demo.txt](docs/assets/demo.txt).*

**Try an index. Keep the evidence. Don't mistake a faster wrong answer for an optimization.**

PlanBench runs two queries against disposable clones of the **same SQLite snapshot**, compares their typed results, and produces one offline report containing both execution plans. It has no runtime dependencies, server, API key or telemetry.

[Open a real report](https://gedouluhui.github.io/planbench-sqlite/) · [Different results](https://gedouluhui.github.io/planbench-sqlite/different.html) · [Budget exhausted](https://gedouluhui.github.io/planbench-sqlite/limited.html)

[中文快速开始](README.zh-CN.md) · [Comparison contract](docs/CONTRACT.md) · [Contributing](CONTRIBUTING.md)

## A useful experiment in one command

With Python 3.11+ (including SQLite), install from this checkout and run:

```sh
python -m pip install .
planbench-sqlite demo --out demo-output
```

Open `demo-output/report.html`. The demonstration creates its own deterministic orders database, compares a customer lookup with and without a candidate index, and checks the returned rows. No data is downloaded. The output directory must be new.

Two counterexamples are included:

```sh
planbench-sqlite compare demo-output/different.json
# Exit 1: a changed predicate returns different rows.

planbench-sqlite compare demo-output/limited.json
# Exit 2: row budget exceeded; equivalence was NOT established.
```

A smaller callback count is an instrumented observation, **not a production speedup**. PlanBench does not recommend indexes automatically.

## Compare your own query

Save this as `case.json` beside a trusted local `shop.sqlite` database:

```json
{
  "schema_version": 1,
  "title": "Customer lookup",
  "database": "shop.sqlite",
  "baseline": {
    "sql": "SELECT id, total_cents FROM orders WHERE customer_id = ? ORDER BY id",
    "parameters": [17]
  },
  "candidate": {
    "sql": "SELECT id, total_cents FROM orders WHERE customer_id = ? ORDER BY id",
    "parameters": [17],
    "indexes": [
      {"name": "orders_customer", "table": "orders", "columns": ["customer_id"]}
    ]
  },
  "comparison": "ordered"
}
```

```sh
planbench-sqlite compare case.json --json report.json --html report.html
```

The database path is relative to the case file, not your shell's directory. Existing report files are refused unless `--force` is supplied. Inputs and SQLite sidecars cannot be chosen as outputs, even with `--force`. JSON and HTML are staged together, existing destinations are backed up, and ordinary publication failures roll back both files. If rollback itself fails, clearly named `*.planbench-recovery-*.bak` files are retained and the command exits 2. This is ordinary-failure rollback, not crash atomicity. On filesystems that do not support hard links, exclusive report publication can fail explicitly; no report is silently overwritten.

You can also compare two different SELECT queries by changing `candidate.sql` and its bound parameters. Candidate indexes are optional. Only ordinary nonunique indexes over explicitly named existing columns are supported. There is no arbitrary setup SQL or source migration.

## Compare up to 32 index recipes in one lab

Use `lab` when one query has several index candidates. Each `--index` is the same ordinary index object accepted by a case file. Repeat `--param` in positional order; each value must be one JSON scalar (`17`, `1.5`, `true`, `null`, or a quoted JSON string).

```sh
planbench-sqlite lab shop.sqlite \
  "SELECT id, total_cents FROM orders WHERE customer_id = ? ORDER BY id" \
  --param 17 --comparison ordered \
  --index '{"name":"orders_customer","table":"orders","columns":["customer_id"]}' \
  --index '{"name":"orders_customer_total","table":"orders","columns":["customer_id","total_cents"]}' \
  --json lab.json --html lab.html --cases-dir lab-cases
```

The baseline and every recipe run on a **fresh clone of the same backup snapshot**. Every supplied recipe has an ordered arm, including malformed or blocked recipes. The lab uses the existing exact typed comparison and worst-outcome exit codes: any incomplete arm exits 2; otherwise any changed result exits 1; only all completed matches exit 0. It does not rank recipes by time, select a winner, or recommend an index.

`--cases-dir` must be new. It writes one standard schema-1 case per recipe plus `lab-suite.json`, so the same candidates can be rerun later:

```sh
planbench-sqlite suite lab-cases/lab-suite.json --json suite.json --html suite.html
```

The generated suite takes independent snapshots per case; the lab itself shares one snapshot across arms. `--timeout`, `--max-database-bytes` and `--max-progress-calls` expose bounded lab budgets for larger fixtures. `demo --out demo-output` now also writes `lab.json`, `lab.html`, `lab-cases/`, and a runnable two-recipe lab suite.

## Pinpoint the difference without exporting your data

A `different` result now includes exact matched, missing and extra **row occurrence** counts, schema changes by column position, and bounded type/location examples. Ordered comparisons also identify the first unequal row and changed column positions. Reordering can give zero missing/extra rows while still failing ordered comparison.

Examples point to the first occurrence in that arm's **original returned order**, using zero-based indices—not primary keys or sorted-hash order. At most ten examples/column details are shown; totals remain exact and truncation is explicit. Raw values, lengths and per-row hashes are not added to reports. Same-type cells can still hold different values.

## Run a regression suite in CI

Create `suite.json`:

```json
{
  "suite_version": 1,
  "title": "Orders query regressions",
  "timeout_seconds": 30,
  "cases": [
    {"id": "customer-lookup", "case": "case.json"},
    {"id": "another-query", "case": "another-case.json"}
  ]
}
```

```sh
planbench-sqlite suite suite.json --json suite-report.json --html suite-report.html
```

Every case is accounted for, in input order. Any invalid, blocked, timed-out or unrun case makes the suite inconclusive (exit 2); otherwise any difference gives exit 1; only all equivalent gives exit 0. There is no averaging away failures or passing empty suites. Each case takes an **independent snapshot**; this is not a common snapshot across the entire suite.

Manifests allow 1–50 unique cases, unique IDs and no repeated file aliases. Paths are relative to the manifest. Input preflight is byte-bounded (2 MB each / 16 MB total) and remains outside per-case execution. Each case runs in a fresh spawned worker with a hard outer deadline; worker startup observation, IPC and shutdown consume that deadline. Input-budget exhaustion rejects the entire preflight before outputs, rather than publishing from an incomplete protection inventory. Output protection covers the manifest, every case and every identifiable database/sidecar, including invalid cases.

The demo also generates `suite-clean.json`, `suite-different.json` and `suite-inconclusive.json` with actual expected exit codes 0, 1 and 2. The [example suite report](docs/suite.html) comes from the real generated inconclusive suite, not a hand-authored mockup.

## What the result means

| Result | Exit | Meaning |
|---|---:|---|
| `equivalent` | 0 | Both runs completed; column names/count and the requested typed row comparison match. |
| `different` | 1 | Both runs completed, but the schema, values, multiplicity or required order differ. |
| `inconclusive` | 2 | A run was refused, failed or exceeded a budget. There is no equality conclusion. |
| Invalid input/output | 2 | Case schema, file access or report publication failed. |

`ordered` compares the row sequence. `multiset` ignores row order but retains duplicates. INTEGER `1`, REAL `1.0`, TEXT `'1'` and BLOB `X'31'` are different under this deliberately strict contract. Hashes in reports are diagnostic; they do not decide equality.

This is **one-snapshot evidence**, not proof that arbitrary SQL queries are equivalent. Unordered `LIMIT`, tied sort keys and order-sensitive aggregation may change values after indexing. Zero rows caused by an interrupted query never count as a successful match.

## Under the hood

```text
read-only source ── SQLite backup ── consistent snapshot
                                      ├─ fresh baseline clone ── plan + query ─┐
                                      ├─ fresh recipe clone + indexes ────────┤
                                      └─ fresh recipe clone + indexes ────────┤
                                              exact bounded row comparison ──┴─ JSON / HTML
                     spawned worker + hard outer deadline around the full pipeline
```

- Uses SQLite backup rather than copying the main file and accidentally losing committed WAL data.
- Uses a deny-by-default SQL authorizer before preparing user SQL. Writes, PRAGMA, ATTACH, unknown functions and extension loading are rejected.
- Limits snapshot bytes, result rows, encoded result bytes and progress callbacks. The CLI and suite use a spawned worker with a hard outer deadline around snapshot, index, query, comparison and IPC; incomplete runs remain inconclusive.
- Preserves SQLite's raw plan fields and version instead of treating `EXPLAIN QUERY PLAN` strings as a stable API.
- Adds indexes only on the disposable candidate clone. Existing statistics are retained; no `ANALYZE`, cache flushing or production configuration changes are performed.
- Produces script-free HTML with escaped content, keyboard-accessible disclosure panels, responsive layout and no remote resources.

## Choose the right tool

| If you need… | Use… |
|---|---|
| Manual plans, low-level statement statistics or index suggestions | [SQLite CLI](https://www.sqlite.org/cli.html), including `.eqp`, `.stats`, `.timer` and `.expert` |
| General database conversion, inspection and index management | [sqlite-utils](https://sqlite-utils.datasette.io/en/stable/cli.html) |
| An interactive data publishing/query service | [Datasette](https://docs.datasette.io/en/stable/sql_queries.html) |
| A portable two-arm experiment with explicit result-comparison outcomes | PlanBench SQLite |

The differentiation is the complete experiment workflow, not a new database algorithm or a claim that other tools cannot export HTML.

## Limits, privacy and maturity

This is an early, narrowly scoped tool for **trusted local ordinary SQLite databases**. It is not a sandbox for malicious database files or SQL denial-of-service attacks. The hard watchdog terminates and reaps a worker at the outer deadline, but OS scheduling, kernel I/O and process startup are not real-time guarantees. A pathological post-kill reap can block while failing closed rather than returning with a known live worker. Native SQLite allocations and Python container overhead are not a hard resident-memory cap. SQLite may manage WAL shared-memory sidecars while reading a source.

Paired report publication uses fixed per-user OS-backed destination/pair guards. Cooperating writers cannot overlap a destination transaction; identity changes are detected before replacement and rollback, and rollback never removes or restores over a different inode. This does not protect against a hostile writer that bypasses the guard, and it is not crash atomicity across two filesystem names.

Reports omit result rows and bound parameter values, but **SQL text, SQL literals, identifiers and the database basename remain visible**. Review them before sharing. No redaction engine can be inferred from the omission of rows. Virtual tables, loadable extensions, user-defined functions and nonfinite REAL results are unsupported.

No real-user adoption, production performance gain or cross-platform result is asserted merely because local tests pass. Compatibility and known limits are recorded in the contract.

## Python API

```python
import json
from pathlib import Path
from planbench_sqlite.watchdog import run_experiment_hard
from planbench_sqlite.report import render_html


def main():
    case_file = Path("case.json")
    case = json.loads(case_file.read_text(encoding="utf-8"))
    report = run_experiment_hard(case, base_dir=case_file.parent, timeout_seconds=5.0)
    print(report["status"])
    # render_html(report) returns escaped, standalone HTML; it does not write files.


if __name__ == "__main__":
    main()
```

The `__main__` guard and top-level `main()` are required for Windows and other spawn start methods. For strict duplicate-key/nonfinite JSON rejection and output protection, use the CLI. The Python API validates the parsed dict and returns a report; structurally invalid dicts raise `ValueError`. `run_experiment_hard` uses `spawn`, accepts only exact schema-1 worker evidence over a bounded 4 MiB frame, and fails closed on timeout, early exit, malformed IPC, startup failure or incomplete cleanup. Deadlines below 0.1 seconds fail closed without spawning because synchronous process creation cannot be interrupted. A pathological post-kill reap may block outside real-time guarantees rather than silently abandoning a live worker. `run_experiment` remains available for trusted in-process callers; its elapsed-time checks are cooperative and are not a hard bound or sandbox.

## Develop

```sh
python -m pip install -e .
python -m unittest discover -s tests -v
python scripts/mutation_check.py
python scripts/make_ecommerce_fixture.py .local/ecommerce/shop.sqlite
```

The fixture generator defaults to 1,000,000 deterministic orders plus 10,000 customers, refuses an existing output, verifies `integrity_check`, and prints a SHA-256 fingerprint. CI runs it on Ubuntu and exercises three index recipes followed by the generated regression suite. Tests execute real SQLite databases and real CLI subprocesses, including source-file protection, committed WAL data, result-type distinctions, duplicate multiplicity, incomplete runs and report injection strings. No paid service is needed. Build with `python -m pip install build==1.5.0 setuptools==78.1.0 wheel==0.45.1` followed by `python -m build`. See [validation evidence](docs/VALIDATION.md).

MIT licensed. The implementation and demonstration data are original to this project; Python's bundled SQLite retains its own license terms. Development was AI-assisted; correctness claims must be supported by reproducible tests, not authorship claims.

## Quickstart and support

### Problem
Compare two SQLite query/index variants against the same snapshot so a faster wrong answer cannot be mistaken for a safe optimization.

### Install
```sh
python -m pip install .
```

### Success
```sh
planbench-sqlite demo --out demo-output
```
Expected: The deterministic demo writes equivalent, different, and budget-limited evidence; exit 0.

### Deliberate failure
```sh
planbench-sqlite compare demo-output/different.json
```
Expected: The changed predicate produces different typed rows and exits 1.

### Evidence and coverage boundaries
Evidence uses real SQLite databases, backup snapshots including committed WAL data, deny-by-default SQL authorization, strict typed row comparison, a spawned hard-deadline worker, subprocess exit-code tests, transactional output rollback, output protection, and mutation checks. Results are one-snapshot evidence, not a proof that arbitrary SQL queries are equivalent.

### Support status
Version 0.2.2 supports Python 3.11+ with SQLite. It is an early, narrowly scoped tool for trusted local ordinary SQLite databases. Maintenance is best-effort with no SLA or production certification.

### Limitations
It is not a sandbox for malicious databases or SQL denial of service. The CLI hard watchdog is not a hard RSS cap or real-time OS guarantee; the in-process Python API remains cooperative. Reports omit rows and bound values but retain SQL text, literals, identifiers, and the database basename.
