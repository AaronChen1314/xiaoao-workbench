BEGIN;
SET LOCAL lock_timeout='5s';
-- NULL retains the original 20-image default. No existing usage is reset.
ALTER TABLE users ADD COLUMN IF NOT EXISTS formula_daily_limit INTEGER NULL;
-- The service still defaults to 20. Only an explicit system-admin override
-- can use 21..200. The storage ceiling must allow that policy to settle.
ALTER TABLE formula_daily_usage DROP CONSTRAINT IF EXISTS ck_formula_daily_usage;
ALTER TABLE formula_daily_usage ADD CONSTRAINT ck_formula_daily_usage CHECK (used >= 0 AND used <= 200);
COMMIT;
