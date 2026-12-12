-- Multi-team multiple Tencent Meeting accounts, health tracking, and rate-limit state.
-- Idempotent and safe to run against existing production databases.
BEGIN;
SET LOCAL lock_timeout = '5s';

CREATE TABLE IF NOT EXISTS workspace_data_migrations (
    name TEXT PRIMARY KEY
);

ALTER TABLE meeting_credentials DROP CONSTRAINT IF EXISTS uq_meeting_credential_scope;
DROP INDEX IF EXISTS uq_meeting_credential_scope;

ALTER TABLE meeting_credentials ADD COLUMN IF NOT EXISTS open_id VARCHAR(120);
ALTER TABLE meeting_credentials ADD COLUMN IF NOT EXISTS is_default BOOLEAN NOT NULL DEFAULT TRUE;
ALTER TABLE meeting_credentials ADD COLUMN IF NOT EXISTS is_enabled BOOLEAN NOT NULL DEFAULT TRUE;
ALTER TABLE meeting_credentials ADD COLUMN IF NOT EXISTS last_success_at TIMESTAMP;
ALTER TABLE meeting_credentials ADD COLUMN IF NOT EXISTS last_error_at TIMESTAMP;
ALTER TABLE meeting_credentials ADD COLUMN IF NOT EXISTS last_error_message VARCHAR(255);
ALTER TABLE meeting_credentials ADD COLUMN IF NOT EXISTS consecutive_failures INTEGER NOT NULL DEFAULT 0;
ALTER TABLE meeting_credentials ADD COLUMN IF NOT EXISTS rate_limited_until TIMESTAMP;

CREATE INDEX IF NOT EXISTS ix_meeting_credential_scope ON meeting_credentials (scope_type, scope_id);
CREATE INDEX IF NOT EXISTS ix_meeting_credentials_open_id ON meeting_credentials (open_id);
CREATE UNIQUE INDEX IF NOT EXISTS uq_meeting_credentials_open_id ON meeting_credentials (open_id) WHERE open_id IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS uq_meeting_credentials_default_scope ON meeting_credentials (scope_type, scope_id) WHERE is_default = TRUE AND is_enabled = TRUE;

INSERT INTO workspace_data_migrations (name)
VALUES ('20261211_multi_team_meeting_accounts')
ON CONFLICT DO NOTHING;

COMMIT;
