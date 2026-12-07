-- Independently versioned normalization layer; ChemIR and legacy labels are untouched.
CREATE TABLE IF NOT EXISTS method_registry_versions (
    version_id TEXT PRIMARY KEY,
    format TEXT NOT NULL,
    content_hash TEXT NOT NULL UNIQUE,
    bundle_json TEXT NOT NULL CHECK(json_valid(bundle_json)),
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS method_registry_sources (
    version_id TEXT NOT NULL REFERENCES method_registry_versions(version_id),
    paper_key TEXT NOT NULL, reaction_id TEXT NOT NULL, record_hash TEXT NOT NULL,
    PRIMARY KEY(version_id,paper_key,reaction_id)
);
CREATE TABLE IF NOT EXISTS method_registry_catalog_sources (
    version_id TEXT NOT NULL REFERENCES method_registry_versions(version_id),
    paper_key TEXT NOT NULL, legacy_id TEXT NOT NULL, catalog_json TEXT NOT NULL,
    PRIMARY KEY(version_id,paper_key,legacy_id)
);
CREATE TABLE IF NOT EXISTS method_registry_asset_sources (
    version_id TEXT NOT NULL REFERENCES method_registry_versions(version_id),
    path TEXT NOT NULL, sha256 TEXT NOT NULL,
    PRIMARY KEY(version_id,path)
);
CREATE TABLE IF NOT EXISTS editing_methods (
    version_id TEXT NOT NULL REFERENCES method_registry_versions(version_id),
    method_id TEXT NOT NULL, paper_key TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('proposed','confirmed','unresolved')),
    definition_json TEXT NOT NULL CHECK(json_valid(definition_json)),
    PRIMARY KEY(version_id,method_id)
);
CREATE TABLE IF NOT EXISTS legacy_method_mappings (
    version_id TEXT NOT NULL REFERENCES method_registry_versions(version_id),
    paper_key TEXT NOT NULL, legacy_id TEXT NOT NULL,
    mapping_json TEXT NOT NULL CHECK(json_valid(mapping_json)),
    PRIMARY KEY(version_id,paper_key,legacy_id)
);
CREATE TABLE IF NOT EXISTS reaction_method_links (
    version_id TEXT NOT NULL REFERENCES method_registry_versions(version_id),
    paper_key TEXT NOT NULL, reaction_id TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('proposed','confirmed','unresolved')),
    link_json TEXT NOT NULL CHECK(json_valid(link_json)),
    PRIMARY KEY(version_id,paper_key,reaction_id)
);
CREATE TABLE IF NOT EXISTS method_protocols (
    version_id TEXT NOT NULL REFERENCES method_registry_versions(version_id),
    protocol_id TEXT NOT NULL, protocol_json TEXT NOT NULL CHECK(json_valid(protocol_json)),
    PRIMARY KEY(version_id,protocol_id)
);
CREATE TABLE IF NOT EXISTS method_scope_rules (
    version_id TEXT NOT NULL REFERENCES method_registry_versions(version_id),
    rule_id TEXT NOT NULL, rule_json TEXT NOT NULL CHECK(json_valid(rule_json)),
    PRIMARY KEY(version_id,rule_id)
);
CREATE VIEW IF NOT EXISTS v_method_registry_state AS
SELECT v.version_id,v.content_hash,v.created_at,
    (NOT EXISTS (
        SELECT 1 FROM method_registry_sources s LEFT JOIN v_reactions r
            ON r.paper_key=s.paper_key AND r.reaction_id=s.reaction_id
        WHERE s.version_id=v.version_id AND
            (r.record_hash IS NULL OR r.record_hash<>s.record_hash OR r.experiment_class<>'editing')
    ) AND (SELECT count(*) FROM method_registry_sources WHERE version_id=v.version_id)
        = (SELECT count(*) FROM v_reactions WHERE experiment_class='editing')
    AND NOT EXISTS (
        SELECT 1 FROM method_registry_catalog_sources s LEFT JOIN method_catalog c
            ON c.paper_key=s.paper_key AND c.method_id=s.legacy_id
        WHERE s.version_id=v.version_id AND (c.method_json IS NULL OR c.method_json<>s.catalog_json)
    ) AND (SELECT count(*) FROM method_registry_catalog_sources WHERE version_id=v.version_id)
        = (SELECT count(*) FROM method_catalog)
    AND NOT EXISTS (
        SELECT 1 FROM method_registry_asset_sources s LEFT JOIN reaction_assets a ON a.path=s.path
        WHERE s.version_id=v.version_id AND (a.sha256 IS NULL OR a.sha256<>s.sha256 OR a.deleted<>0)
    )) AS is_current
FROM method_registry_versions v
WHERE v.version_id=(SELECT value FROM meta WHERE key='active_method_registry');
CREATE VIEW IF NOT EXISTS v_method_candidates AS
SELECT m.version_id,m.method_id,m.paper_key,m.status,m.definition_json
FROM editing_methods m JOIN v_method_registry_state s ON s.version_id=m.version_id
WHERE s.is_current=1;
CREATE VIEW IF NOT EXISTS v_normalized_methods AS
SELECT * FROM v_method_candidates WHERE status='confirmed';
-- Only explicitly source-reviewed associations enter this view. It is NOT training admission.
CREATE VIEW IF NOT EXISTS v_confirmed_method_links AS
SELECT l.version_id,l.paper_key,l.reaction_id,j.value AS method_id,l.link_json
FROM reaction_method_links l JOIN v_method_registry_state s ON s.version_id=l.version_id,
    json_each(l.link_json,'$.method_ids') j
JOIN editing_methods m ON m.version_id=l.version_id AND m.method_id=j.value
WHERE s.is_current=1 AND l.status='confirmed' AND m.status='confirmed';
