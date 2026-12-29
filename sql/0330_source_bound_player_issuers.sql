CREATE TABLE source_bound_grants (
    grant_id TEXT PRIMARY KEY,
    revision INTEGER NOT NULL CHECK (revision >= 1),
    principal_id TEXT NOT NULL,
    module_id TEXT NOT NULL,
    account_id TEXT NOT NULL,
    scopes_json TEXT NOT NULL,
    secret_token TEXT,
    secret_principal_id TEXT,
    secret_module_id TEXT,
    secret_field TEXT,
    secret_operation_id TEXT,
    status TEXT NOT NULL CHECK (status IN ('active', 'revoked', 'expired', 'unavailable')),
    expires_at TEXT,
    source_id TEXT NOT NULL DEFAULT '',
    UNIQUE (principal_id, module_id, source_id, account_id)
);

INSERT INTO source_bound_grants
    (grant_id, revision, principal_id, module_id, account_id, scopes_json, secret_token,
     secret_principal_id, secret_module_id, secret_field, secret_operation_id, status, expires_at)
SELECT grant_id, revision, principal_id, module_id, account_id, scopes_json, secret_token,
       secret_principal_id, secret_module_id, secret_field, secret_operation_id, status, expires_at
FROM grants;
DROP TABLE grants;
ALTER TABLE source_bound_grants RENAME TO grants;
CREATE INDEX grants_owner_idx
    ON grants (principal_id, module_id, status);

ALTER TABLE login_sessions ADD COLUMN source_id TEXT NOT NULL DEFAULT '';
