-- Existing PostgreSQL deployments only. Pause workers before upgrading.
BEGIN;
ALTER TABLE recovery_cases ADD COLUMN IF NOT EXISTS simulated BOOLEAN NOT NULL DEFAULT false;
UPDATE recovery_cases SET simulated=true WHERE case_id LIKE 'REC-SIM-%';
ALTER TABLE recovery_cases ADD COLUMN IF NOT EXISTS due_at TIMESTAMP;
CREATE INDEX IF NOT EXISTS ix_recovery_cases_due_at ON recovery_cases(due_at);
ALTER TABLE recovery_approvals ADD COLUMN IF NOT EXISTS proposal JSON;
ALTER TABLE webhook_events ADD COLUMN IF NOT EXISTS duplicate_count INTEGER NOT NULL DEFAULT 0;
ALTER TABLE webhook_events ADD COLUMN IF NOT EXISTS case_id VARCHAR(50);
ALTER TABLE gateway_health_snapshots ADD COLUMN IF NOT EXISTS case_id VARCHAR(50);
UPDATE gateway_health_snapshots SET case_id=snapshot_data->>'case_id' WHERE case_id IS NULL;
CREATE INDEX IF NOT EXISTS ix_gateway_health_snapshots_case_id ON gateway_health_snapshots(case_id);
COMMIT;
-- Startup creates the new opt_outs and recovery_credits tables.
