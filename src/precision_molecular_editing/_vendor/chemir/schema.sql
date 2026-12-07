PRAGMA foreign_keys = ON;
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS sync_runs (
    id INTEGER PRIMARY KEY, started_at TEXT NOT NULL, finished_at TEXT,
    status TEXT NOT NULL, summary_json TEXT, error TEXT
);
-- Legacy whole-workspace indexing tables are retained empty for migration compatibility.
-- `commit` imports only selected reaction-package assets, then purges rows from these tables.
CREATE TABLE IF NOT EXISTS source_files (
    path TEXT PRIMARY KEY, paper_key TEXT, kind TEXT NOT NULL,
    sha256 TEXT NOT NULL, size INTEGER NOT NULL, mtime_ns INTEGER NOT NULL,
    content_zlib BLOB, deleted INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL, sync_id INTEGER REFERENCES sync_runs(id)
);
CREATE TABLE IF NOT EXISTS file_versions (
    id INTEGER PRIMARY KEY, path TEXT NOT NULL, sha256 TEXT NOT NULL,
    size INTEGER NOT NULL, content_zlib BLOB, action TEXT NOT NULL,
    recorded_at TEXT NOT NULL, sync_id INTEGER REFERENCES sync_runs(id)
);
CREATE TABLE IF NOT EXISTS reactions (
    paper_key TEXT NOT NULL, reaction_id TEXT NOT NULL,
    direction TEXT NOT NULL, package TEXT NOT NULL, source_path TEXT NOT NULL,
    record_json TEXT NOT NULL CHECK(json_valid(record_json)), record_hash TEXT NOT NULL,
    deleted INTEGER NOT NULL DEFAULT 0, updated_at TEXT NOT NULL,
    PRIMARY KEY(paper_key, reaction_id)
);
CREATE TABLE IF NOT EXISTS reaction_versions (
    id INTEGER PRIMARY KEY, paper_key TEXT NOT NULL, reaction_id TEXT NOT NULL,
    record_json TEXT NOT NULL, record_hash TEXT NOT NULL, action TEXT NOT NULL,
    recorded_at TEXT NOT NULL, sync_id INTEGER REFERENCES sync_runs(id)
);
CREATE TABLE IF NOT EXISTS edits (
    id INTEGER PRIMARY KEY, paper_key TEXT NOT NULL, reaction_id TEXT NOT NULL,
    source_path TEXT NOT NULL, base_hash TEXT NOT NULL, base_json TEXT NOT NULL,
    proposed_json TEXT NOT NULL, proposed_hash TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('pending','conflict','applied','discarded')),
    local_json TEXT, reason TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS one_open_edit ON edits(paper_key,reaction_id)
    WHERE status IN ('pending','conflict');
CREATE TABLE IF NOT EXISTS file_writes (
    id INTEGER PRIMARY KEY, path TEXT NOT NULL, before_zlib BLOB NOT NULL,
    before_hash TEXT NOT NULL, after_hash TEXT NOT NULL,
    status TEXT NOT NULL, created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS method_catalog (
    paper_key TEXT NOT NULL, method_id TEXT NOT NULL, source_path TEXT NOT NULL,
    method_json TEXT NOT NULL, PRIMARY KEY(paper_key, method_id)
);
-- Reaction records and their source evidence live in the database. Molecular_Editing is a staging area.
CREATE TABLE IF NOT EXISTS file_blobs (
    sha256 TEXT PRIMARY KEY CHECK(length(sha256)=64),
    byte_size INTEGER NOT NULL CHECK(byte_size>=0),
    compression TEXT NOT NULL CHECK(compression IN ('none','zlib')),
    payload BLOB NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS reaction_assets (
    path TEXT PRIMARY KEY,
    paper_key TEXT NOT NULL,
    role TEXT NOT NULL,
    media_type TEXT,
    sha256 TEXT NOT NULL REFERENCES file_blobs(sha256),
    size INTEGER NOT NULL CHECK(size>=0),
    mtime_ns INTEGER NOT NULL,
    imported_at TEXT NOT NULL,
    deleted INTEGER NOT NULL DEFAULT 0 CHECK(deleted IN (0,1))
);
CREATE INDEX IF NOT EXISTS reaction_assets_paper ON reaction_assets(paper_key,deleted,role);
CREATE INDEX IF NOT EXISTS reaction_assets_hash ON reaction_assets(sha256);
CREATE TABLE IF NOT EXISTS reaction_asset_versions (
    id INTEGER PRIMARY KEY,
    path TEXT NOT NULL,
    sha256 TEXT NOT NULL REFERENCES file_blobs(sha256),
    size INTEGER NOT NULL,
    action TEXT NOT NULL,
    recorded_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS asset_versions_path ON reaction_asset_versions(path,id);
CREATE TABLE IF NOT EXISTS staging_record_state (
    paper_key TEXT NOT NULL,
    reaction_id TEXT NOT NULL,
    submitted_hash TEXT NOT NULL,
    source_path TEXT NOT NULL,
    committed_at TEXT NOT NULL,
    PRIMARY KEY(paper_key,reaction_id)
);
CREATE INDEX IF NOT EXISTS reactions_source ON reactions(source_path);
CREATE INDEX IF NOT EXISTS reactions_class ON reactions(json_extract(record_json,'$.extensions.extraction.experiment_class'));
CREATE INDEX IF NOT EXISTS reactions_status ON reactions(json_extract(record_json,'$.curation_status'));
CREATE INDEX IF NOT EXISTS versions_record ON reaction_versions(paper_key,reaction_id,id);
CREATE INDEX IF NOT EXISTS files_paper ON source_files(paper_key,deleted);
CREATE VIEW IF NOT EXISTS v_reactions AS
SELECT paper_key, reaction_id, direction, package, source_path,
    json_extract(record_json,'$.curation_status') AS curation_status,
    json_extract(record_json,'$.extensions.extraction.experiment_class') AS experiment_class,
    json_extract(record_json,'$.outcome.target_status') AS target_status,
    json_extract(record_json,'$.mapping.status') AS mapping_status,
    json_extract(record_json,'$.mapping.reaction_smiles') AS mapped_reaction_smiles,
    json_extract(record_json,'$.mechanism.status') AS mechanism_status,
    EXISTS(SELECT 1 FROM edits e WHERE e.paper_key=r.paper_key AND e.reaction_id=r.reaction_id
        AND e.status IN ('pending','conflict')) AS has_pending_edit,
    record_hash, record_json, updated_at
FROM reactions r WHERE deleted=0;
CREATE VIEW IF NOT EXISTS v_species AS
SELECT r.paper_key, r.reaction_id, s.key AS ordinal,
    json_extract(s.value,'$.species_id') AS species_id,
    json_extract(s.value,'$.name') AS name,
    json_extract(s.value,'$.smiles') AS smiles,
    json_extract(s.value,'$.mapped_smiles') AS mapped_smiles,
    json_extract(s.value,'$.structure_id.value') AS structure_id,
    s.value AS species_json
FROM v_reactions r, json_each(r.record_json,'$.species') s;
CREATE VIEW IF NOT EXISTS v_inputs AS
SELECT r.paper_key, r.reaction_id, i.key AS ordinal,
    json_extract(i.value,'$.input_id') AS input_id,
    json_extract(i.value,'$.species_id') AS species_id,
    json_extract(i.value,'$.roles') AS roles_json, i.value AS input_json
FROM v_reactions r, json_each(r.record_json,'$.inputs') i;
CREATE VIEW IF NOT EXISTS v_measurements AS
SELECT r.paper_key, r.reaction_id, m.key AS ordinal,
    json_extract(m.value,'$.measurement_id') AS measurement_id,
    json_extract(m.value,'$.kind') AS kind,
    json_extract(m.value,'$.basis') AS basis,
    json_extract(m.value,'$.quantity.status') AS quantity_status,
    json_extract(m.value,'$.quantity.value') AS value,
    json_extract(m.value,'$.quantity.unit') AS unit, m.value AS measurement_json
FROM v_reactions r, json_each(r.record_json,'$.outcome.measurements') m;
CREATE VIEW IF NOT EXISTS v_evidence AS
SELECT r.paper_key, r.reaction_id, e.key AS ordinal,
    json_extract(e.value,'$.evidence_id') AS evidence_id,
    json_extract(e.value,'$.source') AS source,
    json_extract(e.value,'$.locator') AS locator,
    json_extract(e.value,'$.verification') AS verification, e.value AS evidence_json
FROM v_reactions r, json_each(r.record_json,'$.evidence') e;
CREATE VIEW IF NOT EXISTS v_task_masks AS
SELECT r.paper_key, r.reaction_id, t.key AS task, t.value AS enabled
FROM v_reactions r, json_each(r.record_json,'$.extensions.extraction.task_masks') t;
CREATE VIEW IF NOT EXISTS v_method_links AS
SELECT r.paper_key, r.reaction_id, m.value AS method_id,
    json_extract(c.method_json,'$.name') AS method_name,
    c.method_json AS catalog_json
FROM v_reactions r, json_each(r.record_json,'$.relationships.method_ids') m
LEFT JOIN method_catalog c ON c.paper_key=r.paper_key AND c.method_id=m.value;
