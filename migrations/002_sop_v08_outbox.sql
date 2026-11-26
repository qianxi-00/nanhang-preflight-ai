-- Apply after the shared SOP meeting/task tables exist; safe on retry.
BEGIN;
CREATE TABLE IF NOT EXISTS sop_v08_outbox (
    id varchar(64) PRIMARY KEY,
    meeting_id varchar NOT NULL REFERENCES sop_v07_meetings(id),
    task_id varchar(64) NOT NULL UNIQUE REFERENCES sop_v07_tasks(id),
    event_seq integer NOT NULL,
    body json NOT NULL,
    status varchar(16) NOT NULL,
    ready_at double precision NOT NULL,
    lease varchar(64),
    attempt_count integer NOT NULL DEFAULT 0,
    last_error varchar(64),
    UNIQUE (meeting_id, event_seq)
);
CREATE INDEX IF NOT EXISTS ix_sop_v08_outbox_ready ON sop_v08_outbox(status, ready_at);
COMMIT;
