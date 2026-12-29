CREATE TABLE player_exchange_submissions (
    operation TEXT PRIMARY KEY,
    attempt TEXT NOT NULL,
    expires_at INTEGER NOT NULL
);
CREATE INDEX player_exchange_expiry ON player_exchange_submissions(expires_at);
