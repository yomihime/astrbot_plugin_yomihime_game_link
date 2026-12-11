-- A file may be published before SDK metadata is registered. Its location
-- therefore has a separate lifetime, including failed or interrupted writes.
CREATE TABLE resource_paths (
    asset_id TEXT NOT NULL,
    scope_key TEXT NOT NULL,
    relative_path TEXT NOT NULL COLLATE NOCASE UNIQUE,
    published INTEGER NOT NULL DEFAULT 0 CHECK(published IN (0,1)),
    PRIMARY KEY (asset_id, scope_key)
) WITHOUT ROWID;
