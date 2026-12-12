BEGIN;
SET LOCAL lock_timeout = '5s';
ALTER TABLE secretary_memos ADD COLUMN IF NOT EXISTS web_request_id VARCHAR(64) NULL;
ALTER TABLE secretary_memos ADD COLUMN IF NOT EXISTS web_payload_hash VARCHAR(64) NULL;
CREATE UNIQUE INDEX IF NOT EXISTS uq_secretary_memo_web_request ON secretary_memos (user_id, web_request_id);
COMMIT;
