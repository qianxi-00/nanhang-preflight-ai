-- Body of QA 003. tools.qa_migrate supplies the target, transaction, manifest
-- checks, legacy mappings and final reconciliation. Never run this body alone.
ALTER TABLE qa_index_documents ADD COLUMN enabled BOOLEAN NOT NULL DEFAULT TRUE;
ALTER TABLE qa_index_documents ADD COLUMN deleted BOOLEAN NOT NULL DEFAULT FALSE;
ALTER TABLE qa_index_versions ADD COLUMN display_name TEXT;
ALTER TABLE qa_index_versions ADD COLUMN category TEXT;
ALTER TABLE qa_index_versions ADD COLUMN actual_format VARCHAR(8);
ALTER TABLE qa_index_outbox RENAME TO qa_073_index_outbox;
DROP INDEX ix_qa_index_outbox_ready;
CREATE TABLE qa_index_outbox (
    document_id VARCHAR(128) NOT NULL,
    version INTEGER NOT NULL,
    status VARCHAR(16) NOT NULL,
    payload JSON NOT NULL,
    ready_at DOUBLE PRECISION,
    attempts INTEGER NOT NULL,
    lease VARCHAR(32),
    lease_until DOUBLE PRECISION,
    CONSTRAINT pk_qa_index_outbox_003 PRIMARY KEY(document_id, version, status),
    FOREIGN KEY(document_id,version) REFERENCES qa_index_versions(document_id,version)
);
INSERT INTO qa_index_outbox (document_id,version,status,payload,ready_at,attempts,lease,lease_until)
SELECT document_id,version,payload ->> 'status',payload,ready_at,attempts,lease,lease_until FROM qa_073_index_outbox;
CREATE INDEX ix_qa_index_outbox_ready ON qa_index_outbox(ready_at);
