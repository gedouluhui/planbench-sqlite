# Changelog


## 0.2.2 — 2026-11-30

- Validate Windows guard ownership and protected DACLs, retain directory handles against renames, bind locks to opened file identities, and keep the versioned cache under private LocalAppData.

- Align public governance, bilingual quickstarts, issue templates, and documentation validation.
- Run CLI and suite experiments in spawned workers with hard outer deadlines, bounded IPC, fail-closed schema-1 evidence, and termination/reaping; retain the cooperative in-process API for trusted callers.
- Enforce exact schema-1 IPC structure and cross-field evidence consistency, explicit bounded framing, managed construction cleanup, kill escalation and fail-closed pathological reaping.
- Publish paired JSON/HTML reports with staged backups and reverse-order rollback, retaining named recovery backups if restoration fails.
- Guard canonical destinations/inodes and output pairs with fixed per-user OS locks, revalidate identities before replace/rollback, mark hard-link publication immediately, and make post-commit cleanup best-effort.
- Add real CLI/suite native-timeout integrations and spawn-safe public Python examples.
- Pin external Actions to resolved commit SHAs and build tooling to tested exact versions; record reproducible validation evidence.

## Unreleased

- Add the multi-arm `lab` CLI and Python API for one query plus up to 32 user-supplied ordinary index recipes, with a fresh clone per arm from one backup snapshot.
- Account for every recipe, including malformed and blocked candidates, while preserving exact typed comparison and the existing equivalent/different/inconclusive exit codes 0/1/2; never select a timing-based winner.
- Generate reusable schema-1 cases and a suite manifest from a lab, and extend the offline demo with lab JSON, HTML and a runnable two-recipe suite.
- Add a deterministic million-order e-commerce fixture and an Ubuntu CI lab/suite job; trigger CI for `v*` tags as well as main pushes and pull requests.

## 0.2.1 — 2026-11-29

- Reject contradictory schema/equality evidence, delayed trailing IPC bytes and malformed framed reports without establishing equivalence.
- Keep worker termination/reaping on endpoint-close interrupts, distinguish pipe EOF from queued trailing bytes, and preserve recovery backups across publication/rollback interrupt boundaries.
- Expose retained rollback backup paths in CLI errors; add real native-timeout CLI/suite integrations and spawn-safe examples.
- Escalate cleanup interrupts to kill/reap, accept valid ordered schema-plus-row differences, and reject fabricated schema/example totals.
- Treat post-commit cleanup interrupts as best-effort cleanup rather than cancellation of already published reports.
- Verify 123 source tests on Windows/Python 3.12.3; external installed-artifact and hosted CI results are recorded separately.

## 0.2.0 — Difference evidence and regression suites

- Explain complete mismatches with exact row-occurrence counts, zero-based source positions, schema changes and bounded type evidence without exporting raw rows.
- Add strict suite manifests with a full ordered case ledger, worst-outcome exit codes, independent snapshots and a cooperative run budget.
- Protect all identifiable suite inputs/sidecars before execution and refuse input-budget exhaustion before publishing a partial inventory.
- Add script-free suite reports, per-case expandable evidence and deterministic three-outcome suite examples.
- Ship a reproducible isolated mutation verifier, including its NOP/crash classification controls.
- Configure built-wheel CI checks and a macOS matrix in addition to Windows/Ubuntu. A configured matrix is not a claim that unrun jobs passed.
- Keep case schema1 and add optional report fields without changing existing0/1/2 outcome codes.

## 0.1.0 — Initial alpha

- Run two SQLite query/index variants against clones of one backup snapshot.
- Compare exact typed row sequences or multisets, including duplicates and column names.
- Distinguish equivalent, different and inconclusive outcomes with CLI exit codes.
- Bound snapshot copying, index growth, execution and result retention; reject unsupported SQL operations and virtual modules.
- Generate escaped, script-free offline HTML plus JSON evidence.
- Include deterministic equivalent, different and budget-limited examples.

This is an early local experiment tool, not a production performance benchmark, SQL equivalence prover or hostile-input sandbox. See the evidence contract for restrictions.
