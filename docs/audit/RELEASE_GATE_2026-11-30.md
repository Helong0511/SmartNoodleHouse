# Production release gate snapshot

Current main CI is green (12/12) on `326c504b2aaa4e66806547cb191daa6e25632ca0`. This is repository CI evidence only, not proof of production deployment.

Production remains blocked on credential rotation, production configuration, MySQL/Redis provisioning, production schema review and migration rehearsal, backup restoration evidence, TLS/reverse-proxy verification, monitoring/alerting, object-storage policy, payment and delivery-provider sandbox acceptance, mini-program review and release, capacity testing, and rollback rehearsal.

InsightFace face identification remains hard-stopped pending commercial model authorization, privacy impact assessment/legal review, consent/revocation/deletion/retention controls, and real CPU end-to-end validation.

Python dependency update PRs must update `backend/requirements.lock` using the Python 3.11/Linux target resolver and pass lock consistency, backend, MySQL, and security checks. High-risk customer merge, ledger, lock-order, and revenue reporting changes require current-main integration and database-specific verification.
