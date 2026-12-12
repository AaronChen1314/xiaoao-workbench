-- Additive only. due_at keeps its original reminder meaning, never a deadline.
BEGIN;
SET LOCAL lock_timeout = '5s';
ALTER TABLE secretary_memos ADD COLUMN IF NOT EXISTS priority VARCHAR(12) NOT NULL DEFAULT 'normal';
ALTER TABLE secretary_memos ADD COLUMN IF NOT EXISTS deadline_at TIMESTAMP NULL;
ALTER TABLE secretary_memos ADD COLUMN IF NOT EXISTS archived_from VARCHAR(16) NULL;
ALTER TABLE secretary_memos ADD COLUMN IF NOT EXISTS reminder_version VARCHAR(64) NULL;
ALTER TABLE secretary_memos ADD COLUMN IF NOT EXISTS reminder_suppressed BOOLEAN NOT NULL DEFAULT FALSE;
ALTER TABLE secretary_memos ADD COLUMN IF NOT EXISTS revision INTEGER NOT NULL DEFAULT 1;
COMMIT;
