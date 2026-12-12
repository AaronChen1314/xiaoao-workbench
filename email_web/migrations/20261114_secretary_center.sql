-- Additive migration. Keep existing rows, schedules, OAuth and backups intact.
BEGIN;
ALTER TABLE secretary_preferences ADD COLUMN IF NOT EXISTS enabled BOOLEAN NOT NULL DEFAULT TRUE;
ALTER TABLE secretary_preferences ADD COLUMN IF NOT EXISTS qq_enabled BOOLEAN NOT NULL DEFAULT TRUE;
ALTER TABLE secretary_preferences ADD COLUMN IF NOT EXISTS email_enabled BOOLEAN NOT NULL DEFAULT TRUE;
ALTER TABLE secretary_preferences ADD COLUMN IF NOT EXISTS meeting_reminders_enabled BOOLEAN NOT NULL DEFAULT TRUE;
ALTER TABLE secretary_preferences ADD COLUMN IF NOT EXISTS meeting_reminder_minutes INTEGER NOT NULL DEFAULT 10;
COMMIT;
