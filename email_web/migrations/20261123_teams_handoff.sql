BEGIN;
SET LOCAL lock_timeout = '5s';
CREATE TABLE IF NOT EXISTS teams (
    id SERIAL PRIMARY KEY,
    name VARCHAR(120) NOT NULL,
    primary_admin_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
    backup_admin_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
    status VARCHAR(20) NOT NULL DEFAULT 'active',
    created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS ix_teams_primary_admin_id ON teams(primary_admin_id);
CREATE INDEX IF NOT EXISTS ix_teams_backup_admin_id ON teams(backup_admin_id);
CREATE INDEX IF NOT EXISTS ix_teams_status ON teams(status);
ALTER TABLE users ADD COLUMN IF NOT EXISTS team_id INTEGER REFERENCES teams(id) ON DELETE SET NULL;
ALTER TABLE users ADD COLUMN IF NOT EXISTS session_revision INTEGER;
CREATE INDEX IF NOT EXISTS ix_users_team_id ON users(team_id);

INSERT INTO teams(name, primary_admin_id)
SELECT COALESCE(NULLIF(u.display_name, ''), u.username), u.id
FROM users u
WHERE u.role = 'admin'
  AND u.team_id IS NULL
  AND NOT EXISTS (SELECT 1 FROM teams t WHERE t.primary_admin_id = u.id);
UPDATE users u SET team_id = t.id
FROM teams t
WHERE u.team_id IS NULL AND (u.id = t.primary_admin_id OR u.parent_admin_id = t.primary_admin_id);
COMMIT;
