-- Apply to the current business database after verifying an encrypted backup.
-- Existing meeting bookings retain their original credential references.
BEGIN;
CREATE TABLE IF NOT EXISTS workspace_data_migrations (
    name TEXT PRIMARY KEY
);
CREATE TABLE IF NOT EXISTS team_memberships (
    team_id INTEGER NOT NULL REFERENCES teams(id) ON DELETE CASCADE,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    permissions_json TEXT NOT NULL DEFAULT '{}',
    PRIMARY KEY (team_id, user_id)
);
CREATE TABLE IF NOT EXISTS meeting_credential_grants (
    credential_id INTEGER NOT NULL REFERENCES meeting_credentials(id) ON DELETE CASCADE,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    PRIMARY KEY (credential_id, user_id)
);

CREATE INDEX IF NOT EXISTS ix_team_memberships_user_id ON team_memberships (user_id);
CREATE INDEX IF NOT EXISTS ix_meeting_credential_grants_user_id ON meeting_credential_grants (user_id);

-- Preserve existing booking entitlements only for the user's own existing team.
-- Unscoped historical records and encrypted credentials are retained as stored.
INSERT INTO meeting_credential_grants (credential_id, user_id)
SELECT c.id, u.id
FROM users u
JOIN teams t ON t.status = 'active' AND
    (t.id = u.team_id OR (u.team_id IS NULL AND t.primary_admin_id = u.parent_admin_id))
JOIN meeting_credentials c ON c.scope_type = 'team' AND c.scope_id = t.id
WHERE u.role = 'user'
AND NOT EXISTS (SELECT 1 FROM workspace_data_migrations WHERE name = '20261204_team_meeting_scope')
AND (
    EXISTS (SELECT 1 FROM user_permissions p WHERE p.user_id = u.id
        AND p.permission_key = 'meeting.book.use' AND p.granted)
    OR (
        NOT EXISTS (SELECT 1 FROM user_permissions p WHERE p.user_id = u.id AND p.permission_key = 'meeting.book.use')
        AND EXISTS (SELECT 1 FROM meeting_access a WHERE a.user_id = u.id AND a.enabled)
    )
)
ON CONFLICT DO NOTHING;
INSERT INTO workspace_data_migrations (name)
VALUES ('20261204_team_meeting_scope')
ON CONFLICT DO NOTHING;
COMMIT;
