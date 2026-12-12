BEGIN;
SET LOCAL lock_timeout = '5s';

CREATE TABLE IF NOT EXISTS user_permissions (
    id SERIAL PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    permission_key VARCHAR(64) NOT NULL,
    granted BOOLEAN NOT NULL DEFAULT TRUE,
    source VARCHAR(24) NOT NULL DEFAULT 'manual',
    granted_by_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
    created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CONSTRAINT uq_user_permission_key UNIQUE (user_id, permission_key)
);

CREATE INDEX IF NOT EXISTS ix_user_permissions_user_id ON user_permissions(user_id);
CREATE INDEX IF NOT EXISTS ix_user_permissions_key_granted ON user_permissions(permission_key, granted);

ALTER TABLE users ADD COLUMN IF NOT EXISTS joined_via_invite_id INTEGER REFERENCES team_invite_codes(id) ON DELETE SET NULL;
ALTER TABLE users ADD COLUMN IF NOT EXISTS joined_via_invite_label VARCHAR(60);
ALTER TABLE users ADD COLUMN IF NOT EXISTS joined_team_at TIMESTAMP;
CREATE INDEX IF NOT EXISTS ix_users_joined_via_invite_id ON users(joined_via_invite_id);

ALTER TABLE team_invite_codes ADD COLUMN IF NOT EXISTS encrypted_code TEXT;
ALTER TABLE team_invite_codes ADD COLUMN IF NOT EXISTS label VARCHAR(60) NOT NULL DEFAULT '默认邀请码';
ALTER TABLE team_invite_codes ADD COLUMN IF NOT EXISTS approval_mode VARCHAR(16) NOT NULL DEFAULT 'direct';
ALTER TABLE team_invite_codes ADD COLUMN IF NOT EXISTS preset_key VARCHAR(32);
ALTER TABLE team_invite_codes ADD COLUMN IF NOT EXISTS permissions_json TEXT NOT NULL DEFAULT '{}';
ALTER TABLE team_invite_codes ADD COLUMN IF NOT EXISTS updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP;
ALTER TABLE team_invite_codes ADD COLUMN IF NOT EXISTS deleted_at TIMESTAMP;
CREATE INDEX IF NOT EXISTS ix_team_invite_codes_deleted_at ON team_invite_codes(deleted_at);

ALTER TABLE team_join_requests ADD COLUMN IF NOT EXISTS invite_label_snapshot VARCHAR(60);
ALTER TABLE team_join_requests ADD COLUMN IF NOT EXISTS requested_permissions_json TEXT;
ALTER TABLE team_join_requests ADD COLUMN IF NOT EXISTS approved_permissions_json TEXT;

-- Idempotent backfill for existing regular team members without explicit user_permissions rows.
INSERT INTO user_permissions (user_id, permission_key, granted, source, created_at, updated_at)
SELECT u.id, k.permission_key,
       CASE
           WHEN k.permission_key IN ('team.overview.view', 'team.invites.manage', 'team.resources.manage') THEN FALSE
           WHEN k.permission_key IN ('meeting.calendar.view', 'meeting.book.use', 'meeting.series.use')
                THEN COALESCE((SELECT ma.enabled FROM meeting_access ma WHERE ma.user_id = u.id LIMIT 1), FALSE)
           WHEN k.permission_key = 'formula.recognize.use'
                THEN (u.formula_daily_limit IS NULL OR u.formula_daily_limit > 0)
           ELSE TRUE
       END,
       'legacy_backfill',
       CURRENT_TIMESTAMP,
       CURRENT_TIMESTAMP
FROM users u
CROSS JOIN (
    VALUES
        ('mail.mailbox.view'),
        ('mail.code.use'),
        ('meeting.calendar.view'),
        ('meeting.book.use'),
        ('meeting.series.use'),
        ('ai_hub.view'),
        ('formula.recognize.use'),
        ('formula.history.use'),
        ('secretary.use'),
        ('qq.assistant.use'),
        ('research.auth_tools.use'),
        ('team.overview.view'),
        ('team.invites.manage'),
        ('team.resources.manage')
) AS k(permission_key)
WHERE u.role = 'user'
  AND NOT (u.team_id IS NULL AND u.parent_admin_id IS NULL AND u.registration_source = 'self_user')
  AND NOT EXISTS (
      SELECT 1 FROM user_permissions up
      WHERE up.user_id = u.id AND up.permission_key = k.permission_key
  );

COMMIT;
