PRAGMA journal_mode=WAL;
CREATE TABLE IF NOT EXISTS projects (
    key TEXT PRIMARY KEY, name TEXT NOT NULL, next_number INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS issues (
    id INTEGER PRIMARY KEY, key TEXT UNIQUE NOT NULL, project_key TEXT NOT NULL REFERENCES projects,
    issue_type TEXT NOT NULL, summary TEXT NOT NULL, description TEXT NOT NULL, priority TEXT NOT NULL,
    status TEXT NOT NULL, resolution TEXT, reporter TEXT NOT NULL, assignee TEXT, created TEXT NOT NULL,
    updated TEXT NOT NULL, resolution_date TEXT, custom_fields_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS issues_updated ON issues(updated, id);
CREATE VIRTUAL TABLE IF NOT EXISTS issue_text USING fts5(summary, description);
CREATE TABLE IF NOT EXISTS issue_components (
    issue_id INTEGER REFERENCES issues, component TEXT NOT NULL, PRIMARY KEY(issue_id, component)
);
CREATE TABLE IF NOT EXISTS issue_labels (
    issue_id INTEGER REFERENCES issues, label TEXT NOT NULL, PRIMARY KEY(issue_id, label)
);
CREATE TABLE IF NOT EXISTS comments (
    id INTEGER PRIMARY KEY, issue_id INTEGER NOT NULL REFERENCES issues, author TEXT NOT NULL,
    body TEXT NOT NULL, created TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS comments_issue ON comments(issue_id);
CREATE TABLE IF NOT EXISTS issue_links (
    id INTEGER PRIMARY KEY, type TEXT NOT NULL, outward INTEGER NOT NULL REFERENCES issues,
    inward INTEGER NOT NULL REFERENCES issues, UNIQUE(type, outward, inward)
);
CREATE TABLE IF NOT EXISTS changelog (
    id INTEGER PRIMARY KEY, issue_id INTEGER NOT NULL REFERENCES issues, author TEXT NOT NULL,
    created TEXT NOT NULL, items_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS changelog_issue ON changelog(issue_id);
CREATE TABLE IF NOT EXISTS audit_log (
    id INTEGER PRIMARY KEY, actor TEXT NOT NULL, operation TEXT NOT NULL, target TEXT NOT NULL,
    created TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS idempotency_keys (
    operation TEXT NOT NULL, key TEXT NOT NULL, result_json TEXT NOT NULL,
    PRIMARY KEY(operation, key)
);
