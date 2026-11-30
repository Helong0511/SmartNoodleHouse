# Production release gate snapshot

Current `main` HEAD is `74f0d7f258b70967aac7cbb688f02345f9b427bc` (PR #266). GitHub Actions check runs for this exact commit completed with **17/17 successful checks** on 2026-11-30. The main-branch run is [46394725979](https://github.com/Helong0511/SmartNoodleHouse/actions/runs/46394725979). This is repository CI evidence only, not proof of production deployment.

Recent repository maintenance merged:
- PR #262 removed the complete `tests/广告追踪/ad_tracking_dll/` tree and replaced its obsolete build checks with deletion assertions.
- PR #264 added the release-gate audit snapshot.
- PR #265 corrected the recorded main SHA in this snapshot.
- PR #266 removed Dependabot targets for the deleted DLL directory.

Production remains blocked on credential rotation, production configuration, MySQL/Redis provisioning, production schema review and migration rehearsal, backup restoration evidence, TLS/reverse-proxy verification, monitoring/alerting, object-storage policy, payment and delivery-provider sandbox acceptance, mini-program review and release, capacity testing, and rollback rehearsal. No production-environment validation evidence has been supplied in this repository review, so production readiness must not be inferred from CI.

InsightFace face identification remains hard-stopped pending commercial model authorization, privacy impact assessment/legal review, consent/revocation/deletion/retention controls, and real CPU end-to-end validation.

Python dependency update PRs must update `backend/requirements.lock` using the Python 3.11/Linux target resolver and pass lock consistency, backend, MySQL, and security checks. High-risk customer merge, ledger, lock-order, and revenue reporting changes require current-main integration and database-specific verification.
