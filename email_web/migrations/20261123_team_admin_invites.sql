BEGIN;
SET LOCAL lock_timeout = '5s';
CREATE TABLE IF NOT EXISTS team_admin_invites (
    id VARCHAR(32) PRIMARY KEY,
    username VARCHAR(80) NOT NULL,
    display_name VARCHAR(120),
    team_name VARCHAR(120),
    nonce VARCHAR(64) NOT NULL,
    created_by INTEGER REFERENCES users(id) ON DELETE SET NULL,
    accepted_by INTEGER REFERENCES users(id) ON DELETE SET NULL,
    created_at TIMESTAMP NOT NULL,
    expires_at TIMESTAMP NOT NULL,
    accepted_at TIMESTAMP,
    revoked_at TIMESTAMP,
    onboarding_seen_at TIMESTAMP
);
ALTER TABLE team_admin_invites ADD COLUMN IF NOT EXISTS team_name VARCHAR(120);
CREATE INDEX IF NOT EXISTS ix_team_admin_invites_username ON team_admin_invites(username);
COMMIT;
