CREATE TABLE IF NOT EXISTS events (
    event_id TEXT PRIMARY KEY NOT NULL,
    ts_ms INTEGER NOT NULL,
    repo TEXT NOT NULL,
    service TEXT NOT NULL,
    env TEXT NOT NULL,
    attrs TEXT NOT NULL,
    rawstring TEXT NOT NULL,
    message TEXT GENERATED ALWAYS AS (json_extract(attrs, '$.message')) VIRTUAL,
    host TEXT GENERATED ALWAYS AS (json_extract(attrs, '$.host')) VIRTUAL,
    level TEXT GENERATED ALWAYS AS (json_extract(attrs, '$.level')) VIRTUAL,
    trace_id TEXT GENERATED ALWAYS AS (json_extract(attrs, '$.trace_id')) VIRTUAL,
    error_type TEXT GENERATED ALWAYS AS (json_extract(attrs, '$."error.type"')) VIRTUAL,
    error_location TEXT GENERATED ALWAYS AS (json_extract(attrs, '$."error.location"')) VIRTUAL
);
CREATE INDEX IF NOT EXISTS repo_time ON events(repo, ts_ms);
CREATE INDEX IF NOT EXISTS service_time ON events(service, ts_ms);
CREATE INDEX IF NOT EXISTS host_time ON events(host, ts_ms);
CREATE INDEX IF NOT EXISTS level_time ON events(level, ts_ms);
CREATE INDEX IF NOT EXISTS trace_time ON events(trace_id, ts_ms);
CREATE INDEX IF NOT EXISTS signature_time ON events(error_type, error_location, ts_ms);
CREATE VIRTUAL TABLE IF NOT EXISTS events_fts USING fts5(message, rawstring, content='events');
CREATE TRIGGER IF NOT EXISTS fts_insert AFTER INSERT ON events BEGIN
    INSERT INTO events_fts(rowid, message, rawstring) VALUES(new.rowid, new.message, new.rawstring);
END;
CREATE TRIGGER IF NOT EXISTS fts_delete AFTER DELETE ON events BEGIN
    INSERT INTO events_fts(events_fts, rowid, message, rawstring)
    VALUES('delete', old.rowid, old.message, old.rawstring);
END;
CREATE TABLE IF NOT EXISTS ingest_stats (
    minute INTEGER NOT NULL,
    service TEXT NOT NULL,
    accepted INTEGER NOT NULL,
    rejected INTEGER NOT NULL,
    PRIMARY KEY(minute, service)
);
