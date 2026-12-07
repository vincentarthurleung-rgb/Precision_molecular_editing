"""Versioned, evidence-aware method normalization; no changes to reaction facts.

Bootstrap output is a review queue, never a source review or a training label.
"""
from __future__ import annotations

from collections import Counter, defaultdict
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re

FORMAT = 'chemir.method-registry/1'
HERE = Path(__file__).resolve().parent
SECTIONS = ('methods', 'legacy_mappings', 'links', 'protocols', 'rules')
STATUSES = {'proposed', 'confirmed', 'unresolved'}


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False)


def digest(value):
    return hashlib.sha256(canonical(value).encode('utf-8')).hexdigest()


def stable_id(prefix, *parts):
    return prefix + digest(parts)[:20]


def load_json(path):
    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError(f'Duplicate JSON key: {key}')
            result[key] = value
        return result
    def reject(value):
        raise ValueError(f'Non-finite JSON number: {value}')
    return json.loads(Path(path).read_text(encoding='utf-8-sig'), object_pairs_hook=unique,
                      parse_constant=reject)


def initialize(con):
    con.executescript((HERE / 'method_registry.sql').read_text(encoding='utf-8'))


def source_snapshot(con):
    records = []
    for row in con.execute("SELECT paper_key,reaction_id,record_json,record_hash FROM v_reactions "
                           "WHERE experiment_class='editing' ORDER BY paper_key,reaction_id"):
        record = json.loads(row['record_json'])
        if digest(record) != row['record_hash']:
            raise ValueError(f"Reaction hash mismatch: {row['reaction_id']}")
        extraction = record.get('extensions', {}).get('extraction', {})
        records.append({
            'paper_key': row['paper_key'], 'reaction_id': row['reaction_id'],
            'record_hash': row['record_hash'], 'curation_status': record['curation_status'],
            'legacy_ids': record['relationships']['method_ids'],
            'study_roles': extraction.get('study_roles', []),
            'evidence_refs': [{k: ev[k] for k in ('evidence_id', 'source', 'locator', 'verification') if k in ev}
                              for ev in record['evidence']],
        })
    catalogs = [{'paper_key': row['paper_key'], 'legacy_id': row['method_id'],
                 'catalog_json': row['method_json']}
                for row in con.execute('SELECT * FROM method_catalog ORDER BY paper_key,method_id')]
    return {'records': records, 'catalogs': catalogs}


def legacy_kind(legacy_id, reaction_ids):
    """Lexical triage only; these kinds are explicitly unreviewed hints."""
    if legacy_id in reaction_ids:
        return 'experiment_record'
    if re.search(r'(?:GP\d*[-_]|procedure|onepot)', legacy_id, re.I):
        return 'protocol_variant'
    if re.search(r'(?:OPT|tableS|[-_]S\d+$|mechanism|gram-scale|recycl|isotope|control)', legacy_id, re.I):
        return 'experiment_group'
    return 'named_method_or_route'


def build(con, policy):
    if not isinstance(policy, dict) or not isinstance(policy.get('papers'), dict) or not policy.get('policy_version'):
        raise ValueError('Policy requires policy_version and papers')
    sources = source_snapshot(con)
    papers = defaultdict(list)
    for row in sources['records']:
        papers[row['paper_key']].append(row)
    catalogs = {(r['paper_key'], r['legacy_id']): json.loads(r['catalog_json']) for r in sources['catalogs']}
    methods, mappings, links, protocols = {}, [], [], {}
    for paper, records in sorted(papers.items()):
        package = paper.split('/')[-1]
        settings = policy['papers'].get(package, {})
        all_ids = sorted({mid for r in records for mid in r['legacy_ids']})
        reaction_ids = {r['reaction_id'] for r in records}
        mapped = {}
        for legacy in all_ids:
            group = settings.get('legacy_groups', {}).get(legacy, settings.get('default_group'))
            if group is None:
                group = 'paper-method' if len(all_ids) == 1 else 'legacy-' + digest(legacy)[:16]
            mid = stable_id('ME-', paper, group)
            catalog = catalogs.get((paper, legacy))
            name = settings.get('groups', {}).get(group)
            name = name or (catalog or {}).get('name') or legacy
            methods.setdefault(mid, {
                'method_id': mid, 'paper_key': paper, 'group_key': group, 'name': name,
                'status': 'proposed', 'claim_kind': 'project_inferred', 'source_reviews': [],
                'definition': {'starting_state': None, 'editing_goal': None, 'critical_system': None},
                'edit_families': [],
                'basis': 'Paper-local candidate identity from explicit grouping policy or existing label; original pages not re-reviewed.',
                'pending': ['method_definition_source_review', 'starting_state_and_stage_review', 'edit_family_review'],
            })
            kind = legacy_kind(legacy, reaction_ids)
            pid = None
            if kind == 'protocol_variant':
                pid = stable_id('MP-', paper, legacy)
                protocols[pid] = {
                    'protocol_id': pid, 'paper_key': paper, 'method_ids': [mid], 'legacy_id': legacy,
                    'status': 'proposed', 'source_reviews': [], 'entry_state': None,
                    'basis': 'Existing procedure/variant label; exact per-trial conditions remain in the reaction record.',
                }
            mapping = {
                'paper_key': paper, 'legacy_id': legacy, 'method_ids': [mid],
                'protocol_ids': [pid] if pid else [], 'kind_hint': kind,
                'status': 'proposed', 'source_reviews': [], 'catalog_present': catalog is not None,
                'basis': 'Label-kind hint and candidate grouping only; not a chemical equivalence decision.',
            }
            mappings.append(mapping)
            mapped[legacy] = mapping
        for record in records:
            mids = sorted({m for legacy in record['legacy_ids'] for m in mapped[legacy]['method_ids']})
            pids = sorted({p for legacy in record['legacy_ids'] for p in mapped[legacy]['protocol_ids']})
            pending = ['association_source_review', 'applies_vs_investigates_review', 'stage_assignment_review']
            if not mids:
                pending.insert(0, 'legacy_method_missing')
            links.append({
                'paper_key': paper, 'reaction_id': record['reaction_id'], 'record_hash': record['record_hash'],
                'legacy_ids': record['legacy_ids'], 'method_ids': mids, 'protocol_ids': pids,
                'study_roles': record['study_roles'], 'operation_ids': [], 'relation': 'unresolved',
                'status': 'proposed' if mids else 'unresolved', 'source_reviews': [], 'pending': pending,
            })
    return {
        'format': FORMAT, 'workspace_id': con.execute("SELECT value FROM meta WHERE key='workspace_id'").fetchone()[0],
        'policy': policy, 'builder_sha256': hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        'sources': sources, 'methods': sorted(methods.values(), key=lambda r: r['method_id']),
        'legacy_mappings': mappings, 'links': links,
        'protocols': sorted(protocols.values(), key=lambda r: r['protocol_id']), 'rules': [],
    }


def require(condition, message):
    if not condition:
        raise ValueError(message)


def index_unique(rows, keys, label):
    result = {}
    require(isinstance(rows, list), label + ' must be a list')
    for row in rows:
        require(isinstance(row, dict), label + ' item must be an object')
        key = tuple(row.get(k) for k in keys)
        require(all(isinstance(v, str) and v.strip() for v in key), label + ': empty key')
        require(key not in result, label + ': duplicate key ' + str(key))
        result[key] = row
    return result


def validate(bundle, con=None):
    """Validate the whole proposal before any insert. Confirmation is explicit and evidence-bound."""
    require(isinstance(bundle, dict) and bundle.get('format') == FORMAT, 'Unsupported registry format')
    require(isinstance(bundle.get('workspace_id'), str) and bundle['workspace_id'], 'Missing workspace identity')
    sources = bundle.get('sources', {})
    records = index_unique(sources.get('records'), ('paper_key', 'reaction_id'), 'source records')
    catalogs = index_unique(sources.get('catalogs'), ('paper_key', 'legacy_id'), 'source catalogs')
    methods = index_unique(bundle.get('methods'), ('method_id',), 'methods')
    mappings = index_unique(bundle.get('legacy_mappings'), ('paper_key', 'legacy_id'), 'legacy mappings')
    links = index_unique(bundle.get('links'), ('paper_key', 'reaction_id'), 'links')
    protocols = index_unique(bundle.get('protocols'), ('protocol_id',), 'protocols')
    rules = index_unique(bundle.get('rules'), ('rule_id',), 'rules')
    require(set(links) == set(records), 'Links must cover every editing record exactly once')
    expected_aliases = {(p, m) for (p, _), r in records.items() for m in r['legacy_ids']}
    require(set(mappings) == expected_aliases, 'Mappings must cover every editing legacy ID exactly once')
    for key, source in records.items():
        require(re.fullmatch('[0-9a-f]{64}', source.get('record_hash', '')) is not None, 'Invalid source record hash')
        require(links[key].get('record_hash') == source['record_hash'], 'Link/source hash mismatch')
        require(links[key].get('legacy_ids') == source['legacy_ids'], 'Legacy IDs cannot be rewritten by normalization')
        require(links[key].get('study_roles') == source['study_roles'], 'Original study_roles must be preserved')
    for (paper, _), source in catalogs.items():
        require(isinstance(json.loads(source['catalog_json']), dict), 'Invalid source catalog JSON')
    assets = {}
    for section in SECTIONS:
        for row in bundle[section]:
            require(row.get('status') in STATUSES, 'Invalid status in ' + section)
            reviews = row.get('source_reviews')
            require(isinstance(reviews, list), 'source_reviews must be a list')
            if row['status'] == 'confirmed':
                require(bool(reviews), 'Confirmation requires explicit source review')
                require(not row.get('pending'), 'Confirmed object still has pending issues')
            for review in reviews:
                require(isinstance(review, dict), 'Source review must be an object')
                for key in ('asset_path', 'asset_sha256', 'locator', 'reviewer', 'reviewed_at', 'statement'):
                    require(isinstance(review.get(key), str) and review[key].strip(), 'Missing source review ' + key)
                path, sha = review['asset_path'], review['asset_sha256']
                require(re.fullmatch('[0-9a-f]{64}', sha) is not None, 'Invalid source asset hash')
                require(path not in assets or assets[path] == sha, 'Conflicting review source hashes')
                assets[path] = sha
            if section == 'methods':
                definition = row.get('definition', {})
                require(isinstance(row.get('paper_key'), str), 'Method needs paper_key')
                require(isinstance(row.get('name'), str) and row['name'].strip(), 'Method needs name')
                if row['status'] == 'confirmed':
                    require(all(isinstance(definition.get(k), str) and definition[k].strip()
                                for k in ('starting_state', 'editing_goal', 'critical_system')),
                            'Confirmed method requires starting state, editing goal and critical system')
            else:
                mids = row.get('method_ids')
                require(isinstance(mids, list) and len(set(mids)) == len(mids), 'method_ids must be a unique list')
                require(all((m,) in methods for m in mids), 'Unknown normalized method reference')
                require(row['status'] != 'confirmed' or bool(mids), 'Confirmed object needs methods')
                for mid in mids:
                    require(methods[mid,]['paper_key'] == row.get('paper_key'), 'Cross-paper association requires a separate equivalence model')
                    if row['status'] == 'confirmed':
                        require(methods[mid,]['status'] == 'confirmed', 'Cannot confirm association to an unconfirmed method')
                for pid in row.get('protocol_ids', []):
                    require((pid,) in protocols, 'Unknown protocol reference')
                    require(protocols[pid,]['paper_key'] == row.get('paper_key'), 'Cross-paper protocol reference')
                    require(set(mids) & set(protocols[pid,]['method_ids']), 'Protocol/method mismatch')
            if section == 'links':
                require(row.get('relation') in {'applies', 'investigates', 'unresolved'}, 'Invalid method relation')
                require(row['status'] != 'confirmed' or row['relation'] != 'unresolved', 'Confirmed link needs a relation')
                require(row['status'] != 'confirmed' or len(row['method_ids']) == 1,
                        'Multi-method stage bindings need a separate contract; retain proposed status')
                require(isinstance(row.get('operation_ids'), list), 'operation_ids must be a list')
                require(not row.get('pending') or row['status'] != 'confirmed', 'Confirmed link still has pending issues')
                if con is not None:
                    reaction = con.execute('SELECT record_json FROM v_reactions WHERE paper_key=? AND reaction_id=?',
                                           (row['paper_key'], row['reaction_id'])).fetchone()
                    require(reaction is not None, 'Missing linked reaction')
                    ids = {o['operation_id'] for o in json.loads(reaction[0])['operations']}
                    require(set(row['operation_ids']) <= ids, 'Unknown operation ID')
            if section == 'rules':
                require(row.get('rule_kind') in {'source_curated', 'training_derived'}, 'Rule needs an origin kind')
                require(row.get('rule_kind') != 'training_derived', 'Training-derived rules belong in versioned ml datasets')
                require(bool(row.get('pattern')), 'Scope rule needs a pattern')
    if con is not None:
        require(con.execute("SELECT value FROM meta WHERE key='workspace_id'").fetchone()[0] == bundle['workspace_id'],
                'Registry belongs to a different database workspace')
        require(source_snapshot(con) == sources, 'Registry source snapshot is stale; rebuild or rebase before importing')
        for path, sha in assets.items():
            asset = con.execute('SELECT sha256,paper_key FROM reaction_assets WHERE path=? AND deleted=0', (path,)).fetchone()
            require(asset is not None and asset['sha256'] == sha, 'Missing or changed review source asset: ' + path)
        for section in SECTIONS:
            for row in bundle[section]:
                for review in row['source_reviews']:
                    asset = con.execute('SELECT paper_key FROM reaction_assets WHERE path=? AND deleted=0',
                                        (review['asset_path'],)).fetchone()
                    require(asset['paper_key'] == row['paper_key'], 'Review source belongs to another paper')
    return assets


def projections(bundle):
    """Single serialization contract shared by insertion and independent verification."""
    return {
        'method_registry_sources': [(r['paper_key'], r['reaction_id'], r['record_hash']) for r in bundle['sources']['records']],
        'method_registry_catalog_sources': [(r['paper_key'], r['legacy_id'], r['catalog_json']) for r in bundle['sources']['catalogs']],
        'method_registry_asset_sources': sorted(validate(bundle).items()),
        'editing_methods': [(r['method_id'], r['paper_key'], r['status'], canonical(r)) for r in bundle['methods']],
        'legacy_method_mappings': [(r['paper_key'], r['legacy_id'], canonical(r)) for r in bundle['legacy_mappings']],
        'reaction_method_links': [(r['paper_key'], r['reaction_id'], r['status'], canonical(r)) for r in bundle['links']],
        'method_protocols': [(r['protocol_id'], canonical(r)) for r in bundle['protocols']],
        'method_scope_rules': [(r['rule_id'], canonical(r)) for r in bundle['rules']],
    }


def import_bundle(con, bundle):
    role = con.execute("SELECT value FROM meta WHERE key='sync_role'").fetchone()
    require(not role or role[0] != 'replica', 'Read-only replica cannot import method definitions')
    require(not con.in_transaction, 'Registry import requires its own transaction')
    con.execute('BEGIN IMMEDIATE')
    try:
        validate(bundle, con)
        content_hash = digest(bundle)
        version_id = 'MR-' + content_hash[:24]
        previous = con.execute('SELECT bundle_json FROM method_registry_versions WHERE version_id=?', (version_id,)).fetchone()
        if previous:
            require(previous[0] == canonical(bundle), 'Registry version collision')
            check_projections(con, version_id, bundle)
        else:
            con.execute('INSERT INTO method_registry_versions VALUES (?,?,?,?,?)',
                        (version_id, FORMAT, content_hash, canonical(bundle), datetime.now(timezone.utc).isoformat(timespec='seconds')))
            for table, rows in projections(bundle).items():
                if rows:
                    marks = ','.join('?' for _ in range(len(rows[0]) + 1))
                    con.executemany(f'INSERT INTO {table} VALUES ({marks})', [(version_id, *row) for row in rows])
        con.execute("INSERT INTO meta(key,value) VALUES ('active_method_registry',?) "
                    'ON CONFLICT(key) DO UPDATE SET value=excluded.value', (version_id,))
        con.commit()
    except Exception:
        con.rollback()
        raise
    return {'version_id': version_id, 'new_version': previous is None, **status(con)}


def active_bundle(con):
    row = con.execute("SELECT bundle_json FROM method_registry_versions WHERE version_id="
                      "(SELECT value FROM meta WHERE key='active_method_registry')").fetchone()
    require(row is not None, 'No active method registry')
    return json.loads(row[0])


def status(con):
    tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if 'method_registry_versions' not in tables:
        return {'active_version': None, 'available': False}
    state = con.execute('SELECT * FROM v_method_registry_state').fetchone()
    if state is None:
        return {'active_version': None, 'available': True, 'versions': con.execute('SELECT count(*) FROM method_registry_versions').fetchone()[0]}
    bundle = active_bundle(con)
    return {
        'active_version': state['version_id'], 'is_current': bool(state['is_current']),
        'versions': con.execute('SELECT count(*) FROM method_registry_versions').fetchone()[0],
        'counts': {key: len(bundle[key]) for key in SECTIONS},
        'method_statuses': dict(Counter(r['status'] for r in bundle['methods'])),
        'link_statuses': dict(Counter(r['status'] for r in bundle['links'])),
        'missing_legacy_records': sum(not r['legacy_ids'] for r in bundle['links']),
        'confirmed_associations': con.execute('SELECT count(*) FROM v_confirmed_method_links').fetchone()[0],
        'training_admission': 'not granted by normalization; use an explicit ML policy and independent label review',
    }


def list_methods(con, include_proposed=False, paper=None, limit=100):
    clauses, values = [], []
    if not include_proposed:
        clauses.append("status='confirmed'")
    if paper:
        clauses.append('(paper_key=? OR paper_key=?)')
        values.extend([paper, 'Molecular_Editing/papers/' + paper])
    sql = 'SELECT definition_json FROM ' + ('v_method_candidates' if include_proposed else 'v_normalized_methods')
    if clauses:
        sql += ' WHERE ' + ' AND '.join(clauses)
    sql += ' ORDER BY paper_key,method_id LIMIT ?'
    values.append(limit)
    return [json.loads(r[0]) for r in con.execute(sql, values)]


def check_projections(con, version_id, bundle):
    for table, expected in projections(bundle).items():
        actual = [tuple(r)[1:] for r in con.execute(f'SELECT * FROM {table} WHERE version_id=?', (version_id,))]
        require(sorted(actual) == sorted(expected), 'Registry projection differs: ' + table)


def verify(con):
    tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if 'method_registry_versions' not in tables:
        active = con.execute("SELECT value FROM meta WHERE key='active_method_registry'").fetchone()
        return {'ok': active is None, 'versions': 0, 'problems': ['Active registry metadata has no tables'] if active else []}
    problems, count = [], 0
    for row in con.execute('SELECT * FROM method_registry_versions ORDER BY version_id'):
        count += 1
        try:
            bundle = json.loads(row['bundle_json'])
            validate(bundle)
            require(row['format'] == FORMAT, 'Stored format mismatch')
            require(digest(bundle) == row['content_hash'], 'Registry content hash mismatch')
            require(row['version_id'] == 'MR-' + row['content_hash'][:24], 'Registry version ID mismatch')
            check_projections(con, row['version_id'], bundle)
        except (ValueError, KeyError, TypeError) as exc:
            problems.append(row['version_id'] + ': ' + str(exc))
    active = con.execute("SELECT value FROM meta WHERE key='active_method_registry'").fetchone()
    if active and not con.execute('SELECT 1 FROM method_registry_versions WHERE version_id=?', (active[0],)).fetchone():
        problems.append('Active registry version missing')
    return {'ok': not problems, 'versions': count, 'problems': problems,
            'is_current': bool(con.execute('SELECT is_current FROM v_method_registry_state').fetchone()[0])
            if active and not problems else None}


def report(bundle):
    validate(bundle)
    methods = {r['method_id']: r for r in bundle['methods']}
    counts = Counter((r['paper_key'], legacy) for r in bundle['links'] for legacy in r['legacy_ids'])
    missing = [r for r in bundle['links'] if not r['legacy_ids']]
    def cell(value):
        return str(value).replace('|', '\\|').replace('\n', ' ')
    lines = [
        '# 编辑方法规范化：第一阶段登记与迁移清单', '',
        '> 日期：2026-11-01；性质：数据库现状审计与方法归并草案。',
        '> 新归并尚未重新核对原始 PDF；proposed 不代表方法已审定，也不代表训练准入。', '',
        '[研究路线](../model_guided_editing_research_plan.md)｜[方法层规范](../method_registry.md)', '',
        f"- 编辑记录：{len(bundle['links'])}；旧方法标识：{len(bundle['legacy_mappings'])}。",
        f"- 候选规范方法：{len(bundle['methods'])}；候选操作标签：{len(bundle['protocols'])}。",
        f"- 缺旧方法标识的编辑记录：{len(missing)}。",
        '- 目录外的标签仍保留，非编辑记录不纳入本次方法类别；无新增实验、映射或产率。',
        '- 旧 method_ids、反应事实、审定状态及任务掩码保持原样。',
        '- kind_hint 只是标签文字的分类提示；关系 applies/investigates、阶段和结构规则待来源核对。', '',
        '## 逐项迁移清单', '',
        '| 文献包 | 旧标识 | 编辑记录数 | 标签类型提示 | 候选方法 | 状态 |',
        '|---|---|---:|---|---|---|',
    ]
    for row in bundle['legacy_mappings']:
        names = '; '.join(f"{m}: {methods[m]['name']}" for m in row['method_ids'])
        lines.append('| ' + ' | '.join(map(cell, [row['paper_key'].split('/')[-1], row['legacy_id'],
                                                counts[row['paper_key'], row['legacy_id']], row['kind_hint'], names,
                                                row['status']])) + ' |')
    lines += ['', '## 缺旧关联的记录', '']
    lines += [f"- `{r['paper_key'].split('/')[-1]}` / `{r['reaction_id']}`：保留 unresolved，未按论文自动补方法。" for r in missing]
    lines += ['', '## 验收边界与后续核对', '',
              '1. 对四篇多标签论文逐项核对方法边界，特别是不同通法、一锅与分步起始状态、路线阶段及机理前体。',
              '2. 单标签论文也要核查其是否混合不同编辑终点或试剂策略，不能因为只有一个旧 ID 就视为同一种方法。',
              '3. 对 confirmed 方法填写起始物状态、编辑目标及关键体系；每个确认均引用数据库原始资产的哈希、位置和审查声明。',
              '4. 反应级关联独立核对，允许同一个旧标识中的反应关联不同方法或多个方法；确认方法不自动确认所有实例。',
              '5. 下一阶段补结构适用规则；本次 rules 为空，不从标签名创造 SMARTS 或机理。',
              '6. 归纳规则只能从开发数据生成；原有测试名单和历史模型不变。', '',
              '## 机器审计参数', '',
              f"- 格式：`{bundle['format']}`。", f"- 内容 SHA-256：`{digest(bundle)}`。",
              f"- 构建器 SHA-256：`{bundle['builder_sha256']}`。",
              '- 输入：SQLite 当前 editing 记录的内容哈希及完整方法目录快照；版本随数据库快照同步。', '']
    return '\n'.join(lines)


def write_new(path, value, markdown=False):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('x', encoding='utf-8', newline='\n') as handle:
        handle.write(value if markdown else json.dumps(value, ensure_ascii=False, indent=2) + '\n')
