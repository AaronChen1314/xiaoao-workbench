-- Step 1 performance indexes (executed in AUTOCOMMIT mode on PostgreSQL).
CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_secretary_memo_user_status_deadline
    ON secretary_memos (user_id, status, deadline_at);

CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_meeting_recipient_user
    ON meeting_recipients (user_id);

CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_meeting_contact_link_contact
    ON meeting_contact_links (contact_id);

CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_secretary_delivery_user_id
    ON secretary_deliveries (user_id, id);

CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_fetch_alert_delivery_status_next
    ON fetch_alert_deliveries (status, next_attempt_at);
