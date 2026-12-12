-- Run after 20261204_team_meeting_scope.sql.
-- Restore explicit calendar-only access for primary-team members.
BEGIN;

INSERT INTO meeting_credential_grants (credential_id, user_id)
SELECT c.id, u.id
FROM users u
JOIN teams t ON t.status = 'active' AND
    (t.id = u.team_id OR (u.team_id IS NULL AND t.primary_admin_id = u.parent_admin_id))
JOIN meeting_credentials c ON c.scope_type = 'team' AND c.scope_id = t.id
JOIN user_permissions calendar ON calendar.user_id = u.id
    AND calendar.permission_key = 'meeting.calendar.view' AND calendar.granted
LEFT JOIN user_permissions booking ON booking.user_id = u.id
    AND booking.permission_key = 'meeting.book.use'
LEFT JOIN meeting_access legacy ON legacy.user_id = u.id
WHERE u.role = 'user' AND u.is_active_flag
AND NOT COALESCE(booking.granted, legacy.enabled, FALSE)
AND NOT EXISTS (
    SELECT 1 FROM user_permissions series
    WHERE series.user_id = u.id AND series.permission_key = 'meeting.series.use'
    AND series.granted AND COALESCE(booking.granted, TRUE)
)
AND NOT EXISTS (
    SELECT 1 FROM workspace_data_migrations WHERE name = '20261206_team_meeting_calendar_grants'
)
AND NOT EXISTS (
    -- Skip prior revocations for this team and member. If the list was
    -- truncated, retain the team's current grants for manual review.
    SELECT 1 FROM audit_logs a
    WHERE a.action = 'meeting_account_revoke' AND a.status = 'success'
        AND a.message LIKE '团队 ' || CAST(t.id AS TEXT) || '，%'
        AND (
            a.message NOT LIKE '%]'
            OR ',' || REPLACE(REPLACE(REPLACE(a.message, ' ', ''), '[', ','), ']', ',')
                LIKE '%,' || CAST(u.id AS TEXT) || ',%'
        )
)
ON CONFLICT DO NOTHING;

INSERT INTO workspace_data_migrations (name)
VALUES ('20261206_team_meeting_calendar_grants')
ON CONFLICT DO NOTHING;

COMMIT;
