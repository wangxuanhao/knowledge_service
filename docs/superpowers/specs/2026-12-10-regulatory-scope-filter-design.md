# Regulatory scope filters and verified backfill

## Scope

The library exposes business and audience for regulator materials and platform rules. It displays each stored value separately and offers values from the current material category. The generic project vocabulary remains available to the existing retrieval and upload clients. Both list filtering and ranked retrieval continue to use the structured applicability arrays.

## Regulatory comparison

A regulation may govern a platform while the implementing rule addresses a merchant. Comparison eligibility enforces project, material category, explicit platform intersection and known effective-date intersection. Business and audience labels provide corroboration for candidates backed by text or a citation. These labels do not establish legal applicability by themselves. Existing confirmed relationships retain their pinned evidence and treatment for real category, platform and date conflicts. Pending candidates from superseded chunks remain reviewable.

## Backfill and rollout

The CSV supplies evidence references and separate approved values. Prepare array payloads, verify the source identity and current version, and populate only fields that are still unknown. Scope revisions preserve the underlying source and update inheriting chunks. Documents with independent overrides, active processing, or evidence conflicts appear in the review output. Verify a disposable project on PostgreSQL and Milvus first. Verify the active application after integration. Apply small batches with version checks and audit receipts, wait for authoritative projection coverage, and reconcile the final scopes and index results.
