BEGIN;
SET LOCAL lock_timeout = '5s';

-- 1. 首次登录初始化服务端持久化状态
ALTER TABLE users ADD COLUMN IF NOT EXISTS onboarding_completed_at TIMESTAMP;
-- 为现有非自助独立用户（系统管理员、团队管理员、已归属团队成员、历史账号）回填已完成时间，避免存量用户再次弹出初始化
UPDATE users
SET onboarding_completed_at = COALESCE(last_login, created_at, CURRENT_TIMESTAMP)
WHERE onboarding_completed_at IS NULL
  AND (
    role <> 'user'
    OR team_id IS NOT NULL
    OR parent_admin_id IS NOT NULL
    OR registration_source <> 'self_user'
  );

-- 2. 系统管理员专属内部备注（与用户/团队管理员可见的 note 严格隔离）
ALTER TABLE users ADD COLUMN IF NOT EXISTS admin_note VARCHAR(500);

-- 3. 全平台审计日志补充功能模块与操作对象字段
ALTER TABLE audit_logs ADD COLUMN IF NOT EXISTS module VARCHAR(40);
ALTER TABLE audit_logs ADD COLUMN IF NOT EXISTS target_object VARCHAR(160);
CREATE INDEX IF NOT EXISTS ix_audit_logs_module_requested_at ON audit_logs (module, requested_at);

COMMIT;
