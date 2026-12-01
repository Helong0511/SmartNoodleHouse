# Production release gate snapshot

Current `main` HEAD is `6a3266d0a6619646f414ccd9b481abffac1de73b` (PR #267). GitHub Actions check runs for this exact commit completed with **12/12 successful checks** on 2026-12-01. This is repository CI evidence only, not proof of production deployment.

Recent repository maintenance merged:
- PR #262 removed the complete `tests/广告追踪/ad_tracking_dll/` tree and replaced its obsolete build checks with deletion assertions.
- PR #264 added the release-gate audit snapshot.
- PR #265 corrected the recorded main SHA.
- PR #266 removed Dependabot targets for the deleted DLL directory.
- PR #268 updated Vite with its npm lockfile and passed CI.
- PR #267 updated the test HTTPX constraint, was rebuilt on the latest main, and passed all 12 required checks after merge.

Open code changes remain blocked where correctness evidence is incomplete:
- PR #269 (boto3) changes only `backend/requirements.txt`; the committed `backend/requirements.lock` is not updated. Its backend, MySQL, and dependency-lock checks failed because dependency installation/lock resolution did not complete. Do not merge until the Python 3.11/Linux lock generator produces and commits the complete resolved lock, followed by `check_requirements_lock.py`, `pip check`, backend tests, MySQL tests, and security checks.
- PR #231 (revenue reporting) still has cross-store and partial-ledger-backfill source-selection risks, and its diff reintroduces a file under the retired DLL directory. Keep draft until those issues are fixed and MySQL integration cases cover mixed store coverage, partial date coverage, missing-ledger days, and cross-day refunds.
- PR #217 (customer write gates), #243 (customer merge ledger origin), and #254 (recharge lock order) are still based on stale/dependent branches and lack the required current-main integration and real MySQL two-session concurrency evidence. Keep draft; static source assertions and SQLite tests are not substitutes.
- Other open backend dependency PRs must update the full runtime lock with the repository's target resolver and pass lock consistency, `pip check`, backend, MySQL, and security checks. A requirements.txt-only bump is not mergeable.

Production remains blocked on evidence not available from repository CI: rotation and revocation of historically exposed third-party credentials; production configuration and secret validation; provisioned and secured MySQL/Redis; production schema comparison and migration rehearsal; isolated backup restoration/PITR evidence; production TLS/reverse-proxy verification; monitoring, alerting and notification drills; object-storage IAM/bucket policy; real payment and delivery-provider sandbox acceptance; mini-program platform review and release; capacity testing; and application/database rollback rehearsal.

InsightFace face identification remains hard-stopped pending commercial model authorization, privacy impact assessment/legal review, consent/revocation/deletion/retention controls, and real CPU end-to-end validation.

No production deployment, production database validation, payment-provider acceptance, backup restoration, or rollback rehearsal has been performed or evidenced in this repository review. Production readiness must not be inferred from CI.
