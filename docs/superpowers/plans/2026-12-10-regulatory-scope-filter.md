# Regulatory scope filtering and backfill Implementation Plan

> **For agentic workers:** REQUIRED: Use superpowers:subagent-driven-development to implement this plan. Steps use checkbox syntax for tracking.

**Goal:** Make legal business and audience scope discoverable and reliably searchable before updating existing regulatory and platform records.

**Architecture:** Present category-scoped vocabularies backed by the existing native scope arrays. Share one regulatory comparison compatibility policy for candidate search and scope corrections. Use the version-checked revision and projection interfaces to backfill data.

**Tech Stack:** FastAPI, PostgreSQL, plain JavaScript, Milvus, pytest, Node test runner.

---

## Task 1 — Library and comparison behavior

- [ ] Add failing tests to the existing audience picker, material vocabulary, regulatory pair matching and correction coverage. The regression pair has a rule for a merchant and a regulation for a platform operator, with evidence for the same activity and intersecting platform and date.
- [ ] Extend `api/projects.py` and `repository/core.py` so the optional material category scopes choices to current visible document rows. Preserve the current no-argument response. Wire the qualifier through `web/workspace-context-ui.js` and display separate business and audience tags in `web/sources-view.js`. Business and audience are immediately discoverable in regulatory materials. Refresh changed asset versions.
- [ ] Make regulatory search prefilters and authoritative pair checks agree for platform and dates. Keep cross-role rules with citation or text evidence. Keep explicit legal tags available for filtering and preserve pinned source versions. Scope revisions should still identify real material/date/platform conflicts and revisions of pending evidence.
- [ ] Run focused Python and Node regressions, inspect the diff, and have the change reviewed.

## Task 2 — Verification and migration

- [ ] Verify the behavior in a disposable project using PostgreSQL and Milvus with controlled rule and regulation fixtures. Check independent audience values, category and business filters, OR within a dimension, AND across dimensions, unknown handling, current versions, old evidence pins, and the regulatory pair.
- [ ] Integrate only these changes into the active workspace. Re-run tests there and compare UI and API capability against the running application. Keep the broader workspace changes intact.
- [ ] Review proposed array payloads against live source/document versions and identify active tasks or linked impact. Use the scope-correction interface for user data. Preserve explicit existing values. Start with a small batch and reconcile authoritative versions and active Milvus rows before increasing throughput.
- [ ] Record successes and the skipped/conflicting rows, and verify representative reads after deployment and backfill.

## Verification matrix

- `knowledge_service/services/regulatory_comparison.py` owns candidate prefilters and `_pair_scope_matches`. `knowledge_service/services/document_scope_correction.py` owns `_comparison_basis`. Cover complementary roles, disjoint platforms, nonoverlapping half-open intervals, invalid material pairings, stale chunks and previously confirmed pins in `tests/service/test_regulatory_comparison.py`, `test_regulatory_sync.py` and `test_document_scope_correction.py`.
- Verify optional category-scoped vocabulary against legal and platform documents with distinct scopes, an excluded chunk and a legacy document without material metadata. The unqualified endpoint retains project vocabulary behavior. Use `node --test tests/service/applicability_ui.test.cjs tests/service/scope-fields.test.cjs tests/service/source-scope-correction.test.cjs` with the targeted library contract and `python -m pytest -q tests/service/test_regulatory_comparison.py tests/service/test_regulatory_sync.py tests/service/test_document_scope_correction.py tests/service/test_milvus_business_filters.py` with the PostgreSQL integration setup documented in `tests/README.md`.
- The real fixture must show PostgreSQL library membership and active, complete Milvus-ranked hits for the same constraints. Verify `specific OR specific` within a dimension, `business AND audience` across dimensions, `unknown_only`, and default exclusion of unknown from a specified value. Verify source-version pins and the absence of stale current hits after a revision. Reconcile the earlier 52 confirmed comparisons, including the 40 raw-label mismatches, against current data and record any live changes separately.
- Check each source/version before writing and each new version after writing. An ambiguous source, conflicting dimensions, unacceptable preview impact, or incomplete index stops that row or batch as appropriate. Keep versioned receipts and record every hold. Bulk apply is gated on a passing disposable project and a live application capability check.
