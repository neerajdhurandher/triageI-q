PRAGMA journal_mode=WAL;
CREATE TABLE IF NOT EXISTS meta (name TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS clusters (
    id TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, service TEXT NOT NULL, owner TEXT NOT NULL,
    title TEXT NOT NULL, first_seen TEXT NOT NULL, last_seen TEXT NOT NULL,
    event_count INTEGER NOT NULL DEFAULT 0, state TEXT NOT NULL DEFAULT 'open',
    class TEXT NOT NULL DEFAULT 'Noise', score REAL NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS cluster_match ON clusters(service, fingerprint, last_seen);
CREATE TABLE IF NOT EXISTS events (
    id TEXT PRIMARY KEY, key TEXT NOT NULL, service TEXT NOT NULL, title TEXT NOT NULL,
    body TEXT NOT NULL, severity TEXT NOT NULL, status TEXT NOT NULL, occurred_at TEXT NOT NULL,
    fingerprint TEXT NOT NULL, normalized_text TEXT NOT NULL, cluster_id TEXT NOT NULL REFERENCES clusters
);
CREATE INDEX IF NOT EXISTS event_members ON events(cluster_id, occurred_at);
CREATE INDEX IF NOT EXISTS event_revision ON events(key, occurred_at);
CREATE INDEX IF NOT EXISTS event_velocity ON events(fingerprint, occurred_at);
CREATE TABLE IF NOT EXISTS scores (
    id INTEGER PRIMARY KEY, cluster_id TEXT NOT NULL REFERENCES clusters, breakdown TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS score_history ON scores(cluster_id, id);
CREATE TABLE IF NOT EXISTS ledger (
    event_id TEXT PRIMARY KEY REFERENCES events, cluster_id TEXT NOT NULL REFERENCES clusters,
    decision TEXT NOT NULL, reason TEXT NOT NULL, rule_version TEXT NOT NULL, created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS changes (
    id TEXT PRIMARY KEY, service TEXT NOT NULL, summary TEXT NOT NULL, occurred_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS alerts (
    cluster_id TEXT PRIMARY KEY REFERENCES clusters, reason TEXT NOT NULL, delivery_status TEXT NOT NULL,
    created_at TEXT NOT NULL, text TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS rca_runs (cluster_id TEXT PRIMARY KEY REFERENCES clusters, report TEXT NOT NULL);
