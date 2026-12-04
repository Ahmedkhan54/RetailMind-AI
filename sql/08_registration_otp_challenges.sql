-- Review-only additive migration: pending email-OTP registrations.
-- Do NOT execute automatically and do NOT run against production from this branch.
-- Apply deliberately (outside the application) before enabling OTP registration.
--
-- Why a separate table: a pending registration is not an account. Nothing is
-- written to `users` until the emailed code is verified, so an unverified
-- address can never hold a session, appear in account lists, or be counted as
-- a user. The table is safe to truncate: it only holds short-lived challenges.
--
-- No existing table, row or column is modified by this migration.

USE retail_sales_db;

CREATE TABLE registration_otp_challenges (
    id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
    email VARCHAR(254) NOT NULL,
    full_name VARCHAR(150) NOT NULL,
    phone VARCHAR(32) NULL,
    -- Same hasher used by `users.password_hash`; never a plaintext password.
    password_hash VARCHAR(255) NOT NULL,
    -- Salted PBKDF2 hash of the six-digit code. The code itself is never stored.
    otp_salt CHAR(32) NOT NULL,
    otp_hash CHAR(64) NOT NULL,
    attempts TINYINT UNSIGNED NOT NULL DEFAULT 0,
    sends TINYINT UNSIGNED NOT NULL DEFAULT 1,
    window_started_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    last_sent_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    expires_at TIMESTAMP NOT NULL,
    created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    PRIMARY KEY (id),
    -- One live challenge per address: a new request replaces it, which also
    -- invalidates the previous code.
    UNIQUE KEY uq_registration_otp_email (email),
    KEY idx_registration_otp_expiry (expires_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_ai_ci;

-- Operational note: rows are deleted on success and on the fifth wrong attempt.
-- Expired rows may be removed by a scheduled job:
--   DELETE FROM registration_otp_challenges WHERE expires_at < NOW() - INTERVAL 1 DAY;

-- Rollback (manual, only if OTP registration is being withdrawn):
-- DROP TABLE registration_otp_challenges;
