CREATE TABLE IF NOT EXISTS sop_session_v1 (
    id VARCHAR(64) PRIMARY KEY,
    meeting VARCHAR(256) NOT NULL UNIQUE,
    state VARCHAR(32) NOT NULL,
    created DOUBLE PRECISION NOT NULL,
    body JSON NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_sop_session_v1_state ON sop_session_v1 (state);
