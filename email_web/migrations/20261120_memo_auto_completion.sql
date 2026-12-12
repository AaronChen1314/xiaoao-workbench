BEGIN;
SET LOCAL lock_timeout = '5s';
ALTER TABLE secretary_memos ADD COLUMN IF NOT EXISTS completion_source VARCHAR(12);
ALTER TABLE secretary_memos ADD COLUMN IF NOT EXISTS auto_completed_at TIMESTAMP;
COMMIT;
