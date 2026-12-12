-- Extend the completed-outcome CHECK while retaining existing claims, receipts and fencing generations.
CREATE TABLE b04_root_outputs_new (
    root_invocation_id TEXT NOT NULL,
    output_identity TEXT NOT NULL,
    payload_fingerprint TEXT NOT NULL CHECK (length(payload_fingerprint) = 64),
    state TEXT NOT NULL CHECK (state IN ('claimed', 'sending', 'completed', 'unknown')),
    output_outcome TEXT CHECK (output_outcome IN ('message', 'tool_returned', 'subscription_enqueued', 'controlled_result', 'no_output')),
    owner_token TEXT NOT NULL,
    claimed_at TEXT NOT NULL,
    lease_expires_at TEXT NOT NULL,
    receipt_status TEXT CHECK (receipt_status IN ('accepted', 'failed', 'unknown')),
    platform_message_id TEXT,
    error_code TEXT,
    updated_at TEXT NOT NULL,
    claim_generation INTEGER NOT NULL CHECK (claim_generation >= 1),
    PRIMARY KEY (root_invocation_id),
    CHECK ((state = 'completed' AND output_outcome IS NOT NULL
            AND ((output_outcome = 'message' AND receipt_status IS NOT NULL)
                OR (output_outcome != 'message' AND receipt_status IS NULL))
            AND ((output_outcome = 'controlled_result' AND error_code IS NOT NULL)
                OR (output_outcome != 'controlled_result' AND error_code IS NULL)))
        OR (state = 'unknown' AND output_outcome IS NULL AND receipt_status IS NULL
            AND error_code = 'interrupted_send')
        OR (state IN ('claimed', 'sending') AND output_outcome IS NULL
            AND receipt_status IS NULL AND error_code IS NULL))
);
INSERT INTO b04_root_outputs_new (root_invocation_id, output_identity, payload_fingerprint, state, output_outcome, owner_token, claimed_at, lease_expires_at, receipt_status, platform_message_id, error_code, updated_at, claim_generation)
SELECT root_invocation_id, output_identity, payload_fingerprint, state, output_outcome, owner_token, claimed_at, lease_expires_at, receipt_status, platform_message_id, error_code, updated_at, claim_generation FROM b04_root_outputs;
DROP TABLE b04_root_outputs;
ALTER TABLE b04_root_outputs_new RENAME TO b04_root_outputs;
CREATE INDEX IF NOT EXISTS b04_root_outputs_retention_idx
    ON b04_root_outputs(state, updated_at);
