-- Review-only additive migration: durable registration send counters.
-- Do NOT execute automatically and do NOT run against production from this branch.
-- Apply deliberately (outside the application) before enabling OTP registration
-- in a new environment. Safe to apply after sql/07 and sql/08.
--
-- Why a table instead of process memory: Render can run more than one instance
-- and restarts on every deploy. A counter kept in Python would be reset by a
-- restart and would not be shared between workers, so the per-IP and global
-- hourly limits could be bypassed simply by waiting for a redeploy. These rows
-- are the shared, durable state the limits are enforced against.
--
-- No existing table, row or column is modified by this migration.

USE retail_sales_db;

CREATE TABLE registration_send_limits (
    -- Bounded bucket name, never an address or an arbitrary caller string:
    --   ip:<validated ip>            one browser/network
    --   global:registration-otp      the whole deployment
    --   notice:<sha256(email)[:32]>  one existing account's notice cooldown
    bucket VARCHAR(190) NOT NULL,
    -- DATETIME keeps exactly the UTC value the application writes; a TIMESTAMP
    -- would be converted through the session time zone on the way back.
    window_started_at DATETIME NOT NULL,
    sends INT UNSIGNED NOT NULL DEFAULT 0,
    updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    PRIMARY KEY (bucket)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

-- Operational note: rows are tiny and are replaced in place when a window
-- resets. Stale windows are removed by the same bounded cleanup that removes
-- expired challenges (`purge_expired_registration_otp_challenges`).

-- Rollback (manual, only if OTP registration is being withdrawn):
-- DROP TABLE registration_send_limits;
