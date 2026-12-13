-- Existing PostgreSQL deployments only. Pause workers before upgrading.
BEGIN;
-- The original SQL bootstrap used UUIDs. The ORM uses string identifiers,
-- including action IDs. Convert only the legacy layout, retaining FK checks.
SET LOCAL TIME ZONE 'UTC';
DO $$
DECLARE
    target text;
    stamp record;
BEGIN
    IF EXISTS (SELECT FROM pg_attribute WHERE attrelid='recovery_actions'::regclass
               AND attname='id' AND atttypid='uuid'::regtype) THEN
        ALTER TABLE audit_logs DROP CONSTRAINT audit_logs_action_id_fkey;
        ALTER TABLE audit_logs ALTER COLUMN action_id TYPE varchar(36) USING action_id::text;
        FOREACH target IN ARRAY ARRAY['webhook_events','recovery_cases','recovery_actions',
            'audit_logs','gateway_health_snapshots','experiments','experiment_assignments',
            'experiment_results','recovery_approvals','channel_bandit_state']
        LOOP
            EXECUTE format('ALTER TABLE %I ALTER COLUMN id DROP DEFAULT,
                ALTER COLUMN id TYPE varchar(36) USING id::text,
                ALTER COLUMN id SET DEFAULT gen_random_uuid()::text', target);
        END LOOP;
        ALTER TABLE audit_logs ADD CONSTRAINT audit_logs_action_id_fkey
            FOREIGN KEY (action_id) REFERENCES recovery_actions(id);
        -- Match UTCDateTime even on connections with a non-UTC session zone.
        FOR stamp IN
            SELECT table_name, column_name FROM information_schema.columns
            WHERE table_schema=current_schema() AND data_type='timestamp with time zone'
              AND table_name IN ('webhook_events','recovery_cases','recovery_actions',
                'audit_logs','gateway_health_snapshots','experiments','experiment_assignments',
                'experiment_results','recovery_approvals','channel_bandit_state')
        LOOP
            EXECUTE format('ALTER TABLE %I ALTER COLUMN %I TYPE timestamp USING %I AT TIME ZONE %L',
                stamp.table_name, stamp.column_name, stamp.column_name, 'UTC');
        END LOOP;
    END IF;
END $$;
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
