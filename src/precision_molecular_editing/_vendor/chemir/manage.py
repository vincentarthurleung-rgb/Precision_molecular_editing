"""Local ChemIR database. Reaction packages submit from staging into a portable SQLite database."""
from __future__ import annotations

import argparse
from collections import Counter
from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import importlib.util
import json
import mimetypes
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import time
import uuid
import zlib

import method_registry

HERE = Path(__file__).resolve().parent
DEFAULT_ROOT = HERE.parent
DEFAULT_DB = HERE / 'reactions.sqlite3'
DIRECTIONS = ('Molecular_Editing',)


def now():
    return datetime.now(timezone.utc).isoformat(timespec='seconds')


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False)


def digest(data):
    return hashlib.sha256(data).hexdigest()


def record_hash(value):
    return digest(canonical(value).encode('utf-8'))


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f'Duplicate JSON key: {key}')
        result[key] = value
    return result


def loads(text):
    def reject(value):
        raise ValueError(f'Non-finite JSON number: {value}')
    return json.loads(text, object_pairs_hook=unique_object, parse_constant=reject)


def parse_records(data, path):
    """No label filtering: draft, failed, supporting, and conflicted records all enter."""
    rows = []
    seen = set()
    for line_no, line in enumerate(data.decode('utf-8-sig').splitlines(), 1):
        if not line.strip():
            continue
        try:
            row = loads(line)
            if not isinstance(row, dict) or row.get('record_type') != 'reaction_instance':
                raise ValueError('Expected a ChemIR reaction_instance')
            rid = row.get('reaction_id')
            if not isinstance(rid, str) or not rid.strip() or rid in seen:
                raise ValueError(f'Missing or duplicate reaction_id: {rid}')
            for key in ('species', 'inputs', 'operations', 'net_edits', 'evidence', 'assets'):
                if not isinstance(row.get(key), list):
                    raise ValueError(f'{key} must be an array')
            for key in ('relationships', 'outcome', 'mapping', 'mechanism', 'extensions'):
                if not isinstance(row.get(key), dict):
                    raise ValueError(f'{key} must be an object')
            seen.add(rid)
            rows.append(row)
        except (ValueError, TypeError) as exc:
            raise ValueError(f'{path}:{line_no}: {exc}') from exc
    if not rows:
        raise ValueError(f'{path}: empty canonical file; refusing a possibly interrupted save')
    return rows


@contextmanager
def operation_lock(db):
    """Coordinate CLI submits, edits, and snapshot imports for one database file."""
    lock = Path(str(db) + '.lock')
    lock.parent.mkdir(parents=True, exist_ok=True)
    with lock.open('a+b') as handle:
        handle.seek(0, 2)
        if handle.tell() == 0:
            handle.write(b'0')
            handle.flush()
        handle.seek(0)
        if os.name == 'nt':
            import msvcrt
            # LK_NBLCK avoids the Windows ten-second implicit retry limit.
            deadline = time.monotonic() + 60
            while True:
                try:
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        raise TimeoutError('Another database operation holds the lock')
                    time.sleep(0.2)
        else:
            import fcntl
            fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            yield
        finally:
            handle.seek(0)
            if os.name == 'nt':
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(handle, fcntl.LOCK_UN)


def connect(db, root):
    db = Path(db).resolve()
    db.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(db, timeout=60)
    con.row_factory = sqlite3.Row
    con.execute('PRAGMA foreign_keys=ON')
    con.execute('PRAGMA journal_mode=WAL')
    con.execute('PRAGMA synchronous=FULL')
    con.executescript((HERE / 'schema.sql').read_text(encoding='utf-8'))
    method_registry.initialize(con)
    try:
        with con:
            saved_id = con.execute("SELECT value FROM meta WHERE key='workspace_id'").fetchone()
            if not saved_id:
                con.execute("INSERT INTO meta(key,value) VALUES ('workspace_id',?)", (uuid.uuid4().hex,))
            set_meta(con, 'schema_version', '2')
            # A database identity must travel with the DB, not depend on its former filesystem location.
            con.execute("DELETE FROM meta WHERE key='workspace_root'")
        if sync_role(con) == 'replica':
            con.execute('PRAGMA query_only=ON')
        return con
    except Exception:
        con.close()
        raise


def meta_value(con, key):
    row = con.execute('SELECT value FROM meta WHERE key=?', (key,)).fetchone()
    return row[0] if row else None


def set_meta(con, key, value):
    con.execute('INSERT INTO meta(key,value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',
                (key, value))


def sync_role(con):
    return meta_value(con, 'sync_role')


def assert_writable(con):
    if sync_role(con) == 'replica':
        raise ValueError('This device is a read-only replica; receive updates from the primary with lan-import')


def lan_db_state(db):
    db = Path(db).resolve()
    if not db.exists():
        return {}
    con = sqlite3.connect(db, timeout=30)
    try:
        tables = {row[0] for row in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if 'meta' not in tables:
            return {}
        return {row[0]:row[1] for row in con.execute('SELECT key,value FROM meta')}
    finally:
        con.close()


def source_path(root, relative):
    path = (Path(root) / relative).resolve()
    if not path.is_relative_to(Path(root).resolve()) or Path(relative).parts[0] not in DIRECTIONS:
        raise ValueError(f'Path escapes the data directories: {relative}')
    return path


def staging_assets(root):
    """Only collect reaction records, their evidence assets, and source PDFs from staging."""
    root = Path(root).resolve()
    papers = root / 'Molecular_Editing' / 'papers'
    if not papers.is_dir():
        raise ValueError(f'Missing reaction staging directory: {papers}')
    result = {}
    packages = sorted(p for p in papers.iterdir() if p.is_dir())
    if not packages:
        raise ValueError(f'No paper packages found in {papers}')
    for package in packages:
        paper_key = package.relative_to(root).as_posix()
        canonical_path = package / 'reaction_records' / 'all_records.jsonl'
        if not canonical_path.is_file():
            raise ValueError(f'Package has no canonical reaction file: {canonical_path}')
        candidates = []
        for folder in (package / 'reaction_records', package / 'assets'):
            if folder.is_dir():
                candidates.extend(p for p in folder.rglob('*') if p.is_file())
        candidates.extend(p for p in package.iterdir() if p.is_file() and p.suffix.lower() == '.pdf')
        for path in candidates:
            if any(part in {'__pycache__', '.git', '.pytest_cache'} for part in path.parts):
                continue
            if path.suffix.lower() in {'.py', '.pyc'} or path.is_symlink() or not path.resolve().is_relative_to(root):
                if path.suffix.lower() in {'.py', '.pyc'}:
                    continue
                raise ValueError(f'Symlink/junction outside the project is not supported: {path}')
            relative = path.relative_to(root).as_posix()
            if path.name == 'all_records.jsonl' and path.parent.name == 'reaction_records':
                role = 'canonical_records'
            elif path.name == 'method_catalog.json':
                role = 'method_catalog'
            elif path.suffix.lower() == '.pdf':
                role = 'source_pdf'
            elif 'assets' in path.relative_to(package).parts:
                role = 'reaction_evidence'
            else:
                role = 'reaction_record_asset'
            result[relative] = (path, paper_key, role)
    return result


def encoded_blob(data, path):
    # Already-compressed formats do not benefit from an extra zlib pass.
    compressed_exts = {'.pdf', '.png', '.jpg', '.jpeg', '.webp', '.gif', '.zip', '.gz', '.mp4', '.mp3'}
    if Path(path).suffix.lower() in compressed_exts:
        return 'none', data
    return 'zlib', zlib.compress(data, level=6)


def decoded_blob(row):
    payload = row['payload']
    data = zlib.decompress(payload) if row['compression'] == 'zlib' else bytes(payload)
    if len(data) != row['byte_size'] or digest(data) != row['sha256']:
        raise ValueError(f"Stored blob failed size/SHA-256 verification: {row['sha256']}")
    return data


def import_asset(con, relative, path, paper_key, role, data, stat):
    sha = digest(data)
    compression, payload = encoded_blob(data, path)
    blob = con.execute('SELECT byte_size,compression,payload FROM file_blobs WHERE sha256=?', (sha,)).fetchone()
    if blob:
        if blob['byte_size'] != len(data):
            raise ValueError(f'Blob hash collision with inconsistent size: {sha}')
    else:
        con.execute('INSERT INTO file_blobs VALUES (?,?,?,?,?)', (sha, len(data), compression, payload, now()))
    previous = con.execute('SELECT sha256,size FROM reaction_assets WHERE path=?', (relative,)).fetchone()
    if previous and previous['sha256'] == sha and previous['size'] == len(data):
        con.execute('UPDATE reaction_assets SET deleted=0,mtime_ns=? WHERE path=?', (stat.st_mtime_ns, relative))
        return 'unchanged'
    action = 'updated' if previous else 'added'
    con.execute('''INSERT INTO reaction_assets(path,paper_key,role,media_type,sha256,size,mtime_ns,imported_at,deleted)
        VALUES (?,?,?,?,?,?,?,?,0)
        ON CONFLICT(path) DO UPDATE SET paper_key=excluded.paper_key,role=excluded.role,
        media_type=excluded.media_type,sha256=excluded.sha256,size=excluded.size,
        mtime_ns=excluded.mtime_ns,imported_at=excluded.imported_at,deleted=0''',
        (relative, paper_key, role, mimetypes.guess_type(path.name)[0], sha, len(data), stat.st_mtime_ns, now()))
    con.execute('INSERT INTO reaction_asset_versions(path,sha256,size,action,recorded_at) VALUES (?,?,?,?,?)',
                (relative, sha, len(data), action, now()))
    return action


def staging_fingerprint(assets):
    result = {}
    for relative, (path, _paper_key, _role) in assets.items():
        stat = path.stat()
        result[relative] = (stat.st_size, stat.st_mtime_ns)
    return result


def commit_staging(con, root):
    """Submit selected reaction package data into SQLite; never mirrors DB changes back to staging."""
    assert_writable(con)
    assets = staging_assets(root)
    starting_fingerprint = staging_fingerprint(assets)
    packages = sorted({item[1] for item in assets.values()})
    # Parse every canonical input before any package is committed.
    canonical_rows = {}
    for relative, (path, paper_key, role) in assets.items():
        if role == 'canonical_records':
            data, _ = stable_read(path)
            canonical_rows[paper_key] = (relative, parse_records(data, relative))

    with con:
        run = con.execute("INSERT INTO sync_runs(started_at,status) VALUES (?,'running')", (now(),)).lastrowid
    stats = Counter()
    try:
        for paper_key in packages:
            with con:
                for relative, (path, item_paper, role) in sorted(assets.items()):
                    if item_paper != paper_key:
                        continue
                    data, stat = stable_read(path)
                    if role == 'canonical_records':
                        parsed = parse_records(data, relative)
                        cached_relative, cached_rows = canonical_rows[paper_key]
                        if cached_relative != relative or [record_hash(r) for r in parsed] != [record_hash(r) for r in cached_rows]:
                            raise ValueError(f'Canonical records changed during submit: {relative}')
                    asset_action = import_asset(con, relative, path, paper_key, role, data, stat)
                    stats['assets_' + asset_action] += 1
                    if role == 'method_catalog':
                        catalog = loads(data.decode('utf-8-sig'))
                        methods = catalog.get('methods') if isinstance(catalog, dict) else None
                        if not isinstance(methods, list):
                            raise ValueError(f'Invalid method catalog: {relative}')
                        mids = [m.get('method_id') for m in methods]
                        if any(not isinstance(m, str) or not m for m in mids) or len(set(mids)) != len(mids):
                            raise ValueError(f'Missing/duplicate catalog method ID: {relative}')
                        con.execute('DELETE FROM method_catalog WHERE source_path=?', (relative,))
                        con.executemany('INSERT INTO method_catalog VALUES (?,?,?,?)',
                                        [(paper_key, m['method_id'], relative, canonical(m)) for m in methods])

                relative, rows = canonical_rows[paper_key]
                active = {r['reaction_id']: r for r in con.execute(
                    'SELECT * FROM reactions WHERE paper_key=? AND deleted=0', (paper_key,))}
                for row in rows:
                    rid = row['reaction_id']
                    staged_hash = record_hash(row)
                    state = con.execute('SELECT submitted_hash FROM staging_record_state WHERE paper_key=? AND reaction_id=?',
                                        (paper_key, rid)).fetchone()
                    current = active.get(rid)
                    edit = con.execute("SELECT * FROM edits WHERE paper_key=? AND reaction_id=? AND status IN ('pending','conflict') ORDER BY id DESC LIMIT 1",
                                       (paper_key, rid)).fetchone()
                    if state and state['submitted_hash'] == staged_hash:
                        stats['records_unchanged'] += 1
                    elif edit:
                        base_hash = edit['base_hash']
                        if staged_hash != base_hash:
                            mark_conflict(con, edit, row, 'database_and_staging_both_changed')
                            stats['record_conflicts'] += 1
                        else:
                            stats['records_database_edit_preserved'] += 1
                        if not state:
                            con.execute('INSERT INTO staging_record_state VALUES (?,?,?,?,?)',
                                        (paper_key, rid, staged_hash, relative, now()))
                    else:
                        if not state and current and current['record_hash'] != staged_hash:
                            raise ValueError(f'Database/staging mismatch during first submit; review this record before import: {paper_key}::{rid}')
                        if not current or current['record_hash'] != staged_hash:
                            save_record(con, paper_key, row, relative,
                                        'staging_added' if not current else 'staging_updated', run)
                            stats['records_added' if not current else 'records_updated'] += 1
                        else:
                            stats['records_already_current'] += 1
                        con.execute('''INSERT INTO staging_record_state VALUES (?,?,?,?,?)
                            ON CONFLICT(paper_key,reaction_id) DO UPDATE SET submitted_hash=excluded.submitted_hash,
                            source_path=excluded.source_path,committed_at=excluded.committed_at''',
                            (paper_key, rid, staged_hash, relative, now()))
                # Staging deletion is not a database deletion; reaction history remains authoritative.
                stats['packages_committed'] += 1

        final_assets = staging_assets(root)
        if set(assets) != set(final_assets) or starting_fingerprint != staging_fingerprint(final_assets):
            raise ValueError('Reaction staging changed during submit; rerun commit to capture the latest version')
        with con:
            con.execute("UPDATE sync_runs SET finished_at=?,status='ok',summary_json=? WHERE id=?",
                        (now(), canonical(dict(stats)), run))
            # Retire the legacy whole-folder index, which also held knowledge notes.
            legacy_rows = con.execute('SELECT (SELECT count(*) FROM source_files)+(SELECT count(*) FROM file_versions)+(SELECT count(*) FROM file_writes)').fetchone()[0]
            if legacy_rows:
                con.execute('DELETE FROM source_files')
                con.execute('DELETE FROM file_versions')
                con.execute('DELETE FROM file_writes')
        if legacy_rows:
            con.execute('PRAGMA wal_checkpoint(TRUNCATE)')
            con.execute('VACUUM')
            stats['legacy_staging_rows_purged'] = legacy_rows
        return dict(stats)
    except Exception as exc:
        with con:
            con.execute("UPDATE sync_runs SET finished_at=?,status='failed',error=? WHERE id=?", (now(), str(exc), run))
        raise


def stable_read(path):
    before = path.stat()
    data = path.read_bytes()
    after = path.stat()
    if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
        raise ValueError(f'File changed while reading; retry sync: {path}')
    return data, after


def save_record(con, paper, row, relative, action, sync_id=None):
    text = canonical(row)
    sha = digest(text.encode('utf-8'))
    con.execute('''INSERT INTO reactions VALUES (?,?,?,?,?,?,?,0,?)
        ON CONFLICT(paper_key,reaction_id) DO UPDATE SET source_path=excluded.source_path,
        record_json=excluded.record_json, record_hash=excluded.record_hash,
        deleted=0, updated_at=excluded.updated_at''',
        (paper, row['reaction_id'], paper.split('/')[0], paper.split('/')[-1], relative, text, sha, now()))
    con.execute('''INSERT INTO reaction_versions
        (paper_key,reaction_id,record_json,record_hash,action,recorded_at,sync_id) VALUES (?,?,?,?,?,?,?)''',
        (paper, row['reaction_id'], text, sha, action, now(), sync_id))


def get_record(con, reaction_id, paper=None):
    sql, values = 'SELECT * FROM reactions WHERE reaction_id=? AND deleted=0', [reaction_id]
    if paper:
        sql += ' AND (paper_key=? OR package=?)'
        values += [paper,paper]
    rows = con.execute(sql,values).fetchall()
    if len(rows) != 1:
        raise ValueError(f'Expected exactly one active record, found {len(rows)}; use --paper for ambiguity')
    return rows[0]


def validate_edit(root, row):
    path = HERE / 'chemir_v3' / 'validate_records.py'
    spec = importlib.util.spec_from_file_location('database_chemir_validator',path)
    if spec is None or spec.loader is None:
        raise ValueError('Project ChemIR validator is unavailable')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    errors = module.validate_record(row)
    if errors:
        raise ValueError('Edited record failed ChemIR validation: ' + ' | '.join(errors[:15]))


def edit_record(con, root, reaction_id, proposed, paper=None, validate=True):
    assert_writable(con)
    existing = get_record(con,reaction_id,paper)
    if proposed.get('reaction_id') != reaction_id:
        raise ValueError('Editing a reaction_id is not supported; preserve the stable identity')
    # Editing is not renewed source review. Old approval and task masks must not silently survive.
    proposed = loads(canonical(proposed))
    if record_hash(proposed) == existing['record_hash']:
        return {'changed':False}
    proposed['curation_status'] = 'draft'
    masks = proposed.get('extensions',{}).get('extraction',{}).get('task_masks',{})
    for task in masks:
        masks[task] = False
    if validate:
        validate_edit(root,proposed)
    text, sha = canonical(proposed),record_hash(proposed)
    with con:
        pending = con.execute("SELECT * FROM edits WHERE paper_key=? AND reaction_id=? AND status IN ('pending','conflict')",
                              (existing['paper_key'],reaction_id)).fetchone()
        if pending:
            con.execute('UPDATE edits SET proposed_json=?,proposed_hash=?,updated_at=? WHERE id=?', (text,sha,now(),pending['id']))
        else:
            con.execute('''INSERT INTO edits (paper_key,reaction_id,source_path,base_hash,base_json,
                proposed_json,proposed_hash,status,created_at,updated_at) VALUES (?,?,?,?,?,?,?,'pending',?,?)''',
                (existing['paper_key'],reaction_id,existing['source_path'],existing['record_hash'],existing['record_json'],text,sha,now(),now()))
        save_record(con,existing['paper_key'],proposed,existing['source_path'],'database_edit')
    return {'changed':True,'reaction_id':reaction_id,'status':'pending','curation_status':'draft'}


def mark_conflict(con, edit, local, reason):
    con.execute("UPDATE edits SET status='conflict',local_json=?,reason=?,updated_at=? WHERE id=?",
                (canonical(local) if local is not None else None,reason,now(),edit['id']))


def sync(con, root):
    # Backwards-compatible command name; synchronization is now a one-way staging submit.
    return commit_staging(con, root)


def resolve(con, root, edit_id, take):
    assert_writable(con)
    edit = con.execute("SELECT * FROM edits WHERE id=? AND status='conflict'", (edit_id,)).fetchone()
    if not edit:
        raise ValueError('Conflict edit ID does not exist')
    path = source_path(root,edit['source_path'])
    local = None
    if path.exists():
        local = next((r for r in parse_records(path.read_bytes(),str(path)) if r['reaction_id']==edit['reaction_id']),None)
    with con:
        if take == 'local':
            if local is None:
                raise ValueError('Staging record is missing; database records are not deleted by staging deletions')
            save_record(con,edit['paper_key'],local,edit['source_path'],'conflict_take_staging')
            staged_hash = record_hash(local)
            con.execute('''INSERT INTO staging_record_state VALUES (?,?,?,?,?)
                ON CONFLICT(paper_key,reaction_id) DO UPDATE SET submitted_hash=excluded.submitted_hash,
                source_path=excluded.source_path,committed_at=excluded.committed_at''',
                (edit['paper_key'],edit['reaction_id'],staged_hash,edit['source_path'],now()))
            con.execute("UPDATE edits SET status='discarded',reason='resolved_take_staging',updated_at=? WHERE id=?",(now(),edit_id))
        else:
            con.execute("UPDATE edits SET status='applied',local_json=NULL,reason='resolved_take_database',updated_at=? WHERE id=?",
                        (now(),edit_id))
            if local is not None:
                staged_hash = record_hash(local)
                con.execute('''INSERT INTO staging_record_state VALUES (?,?,?,?,?)
                    ON CONFLICT(paper_key,reaction_id) DO UPDATE SET submitted_hash=excluded.submitted_hash,
                    source_path=excluded.source_path,committed_at=excluded.committed_at''',
                    (edit['paper_key'],edit['reaction_id'],staged_hash,edit['source_path'],now()))
    return {'edit_id':edit_id,'take':take,'next':'commit_staging' if take == 'local' else 'database_kept_authoritative'}


def stats(con):
    result = {'database_file':Path(con.execute('PRAGMA database_list').fetchone()[2]).name}
    result['sync_role'] = sync_role(con) or 'unassigned'
    result['records'] = con.execute('SELECT count(*) FROM v_reactions').fetchone()[0]
    result['record_packages'] = con.execute('SELECT count(DISTINCT paper_key) FROM v_reactions').fetchone()[0]
    result['reaction_assets'] = con.execute('SELECT count(*) FROM reaction_assets WHERE deleted=0').fetchone()[0]
    result['asset_source_bytes'] = con.execute('SELECT coalesce(sum(size),0) FROM reaction_assets WHERE deleted=0').fetchone()[0]
    result['unique_blobs'] = con.execute('SELECT count(*) FROM file_blobs').fetchone()[0]
    result['blob_payload_bytes'] = con.execute('SELECT coalesce(sum(length(payload)),0) FROM file_blobs').fetchone()[0]
    result['assets_by_role'] = dict(con.execute('SELECT role,count(*) FROM reaction_assets WHERE deleted=0 GROUP BY role'))
    result['legacy_index_rows'] = con.execute('SELECT (SELECT count(*) FROM source_files)+(SELECT count(*) FROM file_versions)+(SELECT count(*) FROM file_writes)').fetchone()[0]
    for key,column in [('experiment_classes','experiment_class'),('curation','curation_status'),('outcomes','target_status')]:
        result[key] = dict(con.execute(f'SELECT {column},count(*) FROM v_reactions GROUP BY {column}'))
    result['editing_curation'] = dict(con.execute("SELECT curation_status,count(*) FROM v_reactions WHERE experiment_class='editing' GROUP BY curation_status"))
    result['open_edits'] = dict(con.execute("SELECT status,count(*) FROM edits WHERE status IN ('pending','conflict') GROUP BY status"))
    last = con.execute('SELECT * FROM sync_runs ORDER BY id DESC LIMIT 1').fetchone()
    result['last_commit'] = dict(last) if last else None
    result['method_registry'] = method_registry.status(con)
    return result


def select_records(con, args):
    clauses, values = [],[]
    for arg,column in [('paper','package'),('direction','direction'),('status','curation_status'),('experiment_class','experiment_class'),('outcome','target_status')]:
        value = getattr(args,arg,None)
        if value:
            if arg == 'paper':
                clauses.append('(r.package=? OR r.paper_key=?)');values.extend([value,value])
            else:
                clauses.append(f'r.{column}=?');values.append(value)
    if getattr(args,'text',None):
        clauses.append('r.record_json LIKE ?');values.append('%'+args.text+'%')
    if getattr(args,'task',None):
        clauses.append('EXISTS (SELECT 1 FROM v_task_masks t WHERE t.paper_key=r.paper_key AND t.reaction_id=r.reaction_id AND t.task=? AND t.enabled=1)')
        values.append(args.task)
    sql = 'SELECT r.* FROM v_reactions r' + (' WHERE ' + ' AND '.join(clauses) if clauses else '') + ' ORDER BY r.paper_key,r.reaction_id'
    if getattr(args,'limit',None):
        sql += ' LIMIT ?';values.append(args.limit)
    return con.execute(sql,values).fetchall()


def set_pointer(record, pointer, value):
    if not pointer.startswith('/'):
        raise ValueError('--set uses a JSON Pointer starting with /')
    parts = [p.replace('~1','/').replace('~0','~') for p in pointer[1:].split('/')]
    target = record
    for part in parts[:-1]:
        target = target[int(part)] if isinstance(target,list) else target[part]
    last = parts[-1]
    if isinstance(target,list):
        target[int(last)] = value
    else:
        if last not in target:
            raise ValueError('Unknown field; use a full --record JSON file to add fields explicitly')
        target[last] = value


def verify(con,root=None):
    integrity = con.execute('PRAGMA integrity_check').fetchone()[0]
    problems = []
    fk_problems = con.execute('PRAGMA foreign_key_check').fetchall()
    if fk_problems:
        problems.append(f'Foreign-key violations: {len(fk_problems)}')
    verified_blobs = 0
    blobs = {}
    for blob in con.execute('SELECT * FROM file_blobs'):
        try:
            decoded_blob(blob)
            blobs[blob['sha256']] = blob['byte_size']
            verified_blobs += 1
        except (ValueError,zlib.error) as exc:
            problems.append(f"Stored blob is corrupt: {blob['sha256']}: {exc}")
    assets = 0
    for asset in con.execute('SELECT path,size,sha256 FROM reaction_assets WHERE deleted=0'):
        assets += 1
        if asset['sha256'] not in blobs:
            problems.append(f"Asset has no stored blob: {asset['path']}")
        elif blobs[asset['sha256']] != asset['size']:
            problems.append(f"Asset/blob sizes differ: {asset['path']}")
    actual = {(r['paper_key'],r['reaction_id']):r['record_hash'] for r in con.execute('SELECT * FROM v_reactions')}
    for row in con.execute('SELECT * FROM v_reactions'):
        if record_hash(loads(row['record_json'])) != row['record_hash']:
            problems.append(f"Direct SQL edit bypassed the edit API: {row['reaction_id']}")
    legacy_rows = con.execute('SELECT (SELECT count(*) FROM source_files)+(SELECT count(*) FROM file_versions)+(SELECT count(*) FROM file_writes)').fetchone()[0]
    if legacy_rows:
        problems.append(f'Legacy file index still contains {legacy_rows} rows; run commit to migrate/purge it')
    registry_check = method_registry.verify(con)
    problems.extend(registry_check['problems'])
    return {'ok':integrity=='ok' and not problems,'sqlite_integrity':integrity,
            'database_records':len(actual),'verified_assets':assets,'verified_blobs':verified_blobs,
            'method_registry':registry_check,'problems':problems}


def file_sha256(path):
    hasher = hashlib.sha256()
    with Path(path).open('rb') as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b''):
            hasher.update(chunk)
    return hasher.hexdigest()


def display_path(path, root):
    resolved = Path(path).resolve()
    try:
        return resolved.relative_to(Path(root).resolve()).as_posix()
    except ValueError:
        return str(resolved)


def lan_primary(con, root=None):
    if sync_role(con) == 'replica':
        raise ValueError('A read-only replica cannot be promoted to primary')
    checked = verify(con)
    if not checked['ok']:
        raise ValueError('Cannot designate primary until database verification passes: ' + '; '.join(checked['problems']))
    device_id = meta_value(con, 'lan_device_id') or uuid.uuid4().hex
    with con:
        set_meta(con, 'sync_role', 'primary')
        set_meta(con, 'lan_device_id', device_id)
    return {'role':'primary','device_id':device_id,'verification':checked}


def lan_export(con, root, output):
    if sync_role(con) != 'primary':
        raise ValueError('Only the primary device can export database snapshots')
    checked = verify(con)
    if not checked['ok']:
        raise ValueError('Cannot export an invalid database: ' + '; '.join(checked['problems']))
    workspace_id = meta_value(con, 'workspace_id')
    if not workspace_id:
        raise ValueError('Database has no project identity')
    output = Path(output).resolve()
    database_path = Path(con.execute('PRAGMA database_list').fetchone()[2]).resolve()
    if output == database_path:
        raise ValueError('Choose an output path different from the active database')
    try:
        output.relative_to((Path(root).resolve() / 'Molecular_Editing').resolve())
    except ValueError:
        pass
    else:
        raise ValueError('Store database snapshots outside the Molecular_Editing staging directory')
    if output.exists():
        raise ValueError(f'Output already exists; choose a new snapshot path: {output.name}')
    output.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix='.' + output.name + '.', suffix='.snapshot-tmp', dir=output.parent)
    os.close(fd)
    try:
        target = sqlite3.connect(temporary, timeout=60)
        try:
            con.backup(target)
            target.execute('PRAGMA journal_mode=DELETE')
        finally:
            target.close()
        check = sqlite3.connect(temporary, timeout=60)
        check.row_factory = sqlite3.Row
        try:
            if check.execute('PRAGMA integrity_check').fetchone()[0] != 'ok':
                raise ValueError('Snapshot failed SQLite integrity_check')
            snapshot_check = verify(check)
            if not snapshot_check['ok']:
                raise ValueError('Snapshot failed content verification: ' + '; '.join(snapshot_check['problems']))
        finally:
            check.close()
        with open(temporary, 'rb+') as handle:
            os.fsync(handle.fileno())
        if output.exists():
            raise ValueError(f'Output appeared while creating snapshot: {output.name}')
        os.replace(temporary, output)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
    return {'output':display_path(output,root),'snapshot_type':'sqlite_database','workspace_id':workspace_id,
            'size_bytes':output.stat().st_size,'sha256':file_sha256(output),'verification':snapshot_check}


def lan_import(db, root, snapshot_path):
    db, root, snapshot_path = Path(db).resolve(), Path(root).resolve(), Path(snapshot_path).resolve()
    if not snapshot_path.is_file():
        raise ValueError(f'Database snapshot does not exist: {snapshot_path}')
    if snapshot_path == db:
        raise ValueError('Snapshot and active database paths must be different')
    try:
        source = sqlite3.connect(snapshot_path.as_uri() + '?mode=ro', uri=True, timeout=60)
        source.row_factory = sqlite3.Row
        source.execute('PRAGMA query_only=ON')
        source_meta = {row['key']:row['value'] for row in source.execute('SELECT key,value FROM meta')}
    except (sqlite3.Error, KeyError) as exc:
        raise ValueError(f'Not a valid database snapshot: {exc}') from exc
    try:
        workspace_id = source_meta.get('workspace_id')
        if not workspace_id:
            raise ValueError('Snapshot has no project identity')
        if source_meta.get('sync_role') != 'primary':
            raise ValueError('Snapshot was not exported by a primary database')
        source_check = verify(source)
        if not source_check['ok']:
            raise ValueError('Snapshot failed database verification: ' + '; '.join(source_check['problems']))

        local_state = lan_db_state(db) if db.exists() else {}
        local_role = local_state.get('sync_role')
        if local_role == 'primary':
            raise ValueError('A primary database cannot be replaced by a replica snapshot')
        local_has_data = False
        if db.exists():
            probe = sqlite3.connect(db, timeout=30)
            try:
                tables = {row[0] for row in probe.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                if 'reactions' in tables:
                    local_has_data = probe.execute('SELECT EXISTS(SELECT 1 FROM reactions)').fetchone()[0] == 1
                if 'reaction_assets' in tables:
                    local_has_data = local_has_data or probe.execute('SELECT EXISTS(SELECT 1 FROM reaction_assets)').fetchone()[0] == 1
                if 'edits' in tables and probe.execute("SELECT EXISTS(SELECT 1 FROM edits WHERE status IN ('pending','conflict'))").fetchone()[0]:
                    raise ValueError('Local database has pending edits/conflicts; export a backup and resolve them before importing')
            finally:
                probe.close()
        if local_has_data and local_role != 'replica':
            raise ValueError('Import target already contains a non-replica database; choose an empty replica DB path')
        if local_role == 'replica' and local_state.get('workspace_id') != workspace_id:
            raise ValueError('Snapshot belongs to a different project database')

        db.parent.mkdir(parents=True, exist_ok=True)
        fd, temporary = tempfile.mkstemp(prefix='.' + db.name + '.', suffix='.import-tmp', dir=db.parent)
        os.close(fd)
        try:
            target = sqlite3.connect(temporary, timeout=60)
            target.row_factory = sqlite3.Row
            try:
                source.backup(target)
                local_device_id = local_state.get('lan_device_id') if local_role == 'replica' else None
                with target:
                    set_meta(target, 'sync_role', 'replica')
                    set_meta(target, 'lan_device_id', local_device_id or uuid.uuid4().hex)
                    target.execute("DELETE FROM meta WHERE key='workspace_root'")
                target_check = verify(target)
                if not target_check['ok']:
                    raise ValueError('Prepared replica failed verification: ' + '; '.join(target_check['problems']))
                target.execute('PRAGMA wal_checkpoint(TRUNCATE)')
            finally:
                target.close()

            backup_path = None
            if db.exists():
                old = sqlite3.connect(db, timeout=30)
                try:
                    checkpoint = old.execute('PRAGMA wal_checkpoint(TRUNCATE)').fetchone()
                    if checkpoint and checkpoint[0] != 0:
                        raise ValueError('Could not checkpoint the existing replica database; close database viewers and retry')
                finally:
                    old.close()
                for suffix in ('-wal','-shm'):
                    sidecar = Path(str(db) + suffix)
                    if sidecar.exists():
                        sidecar.unlink()
                archive_dir = root / '.tmp' / 'archives'
                archive_dir.mkdir(parents=True, exist_ok=True)
                stamp = datetime.now().astimezone().strftime('%Y%m%d_%H%M%S')
                backup_path = archive_dir / f'reactions_before_lan_import_{stamp}.sqlite3'
                if backup_path.exists():
                    raise ValueError(f'Local rollback backup already exists: {backup_path.name}')
                old = sqlite3.connect(db, timeout=60)
                backup = sqlite3.connect(backup_path)
                try:
                    old.backup(backup)
                finally:
                    backup.close()
                    old.close()
            try:
                os.replace(temporary, db)
            except Exception:
                if backup_path and backup_path.exists() and not db.exists():
                    os.replace(backup_path, db)
                raise
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)
        return {'role':'replica','database_file':db.name,'workspace_id':workspace_id,
                'records':source_check['database_records'],'assets':source_check['verified_assets'],
                'rollback_backup':display_path(backup_path,root) if backup_path else None}
    finally:
        source.close()


def add_filters(parser, limit=False):
    parser.add_argument('--paper')
    parser.add_argument('--direction',choices=DIRECTIONS)
    parser.add_argument('--status',choices=['draft','reviewed','issue_data'])
    parser.add_argument('--class',dest='experiment_class')
    parser.add_argument('--outcome')
    parser.add_argument('--task')
    parser.add_argument('--text')
    if limit:
        parser.add_argument('--limit',type=int,default=20)


def emit(value):
    print(json.dumps(value,ensure_ascii=False,indent=2,default=str),flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root',type=Path,default=DEFAULT_ROOT)
    parser.add_argument('--db',type=Path,default=DEFAULT_DB)
    sub = parser.add_subparsers(dest='command',required=True)
    for command in ['commit','sync','status','verify','conflicts']:
        sub.add_parser(command)
    search = sub.add_parser('search');add_filters(search,limit=True)
    show = sub.add_parser('show');show.add_argument('reaction_id');show.add_argument('--paper')
    edit = sub.add_parser('edit');edit.add_argument('reaction_id');edit.add_argument('--paper')
    source = edit.add_mutually_exclusive_group(required=True)
    source.add_argument('--record',type=Path)
    source.add_argument('--set',nargs=2,metavar=('JSON_POINTER','JSON_VALUE'))
    resolution = sub.add_parser('resolve');resolution.add_argument('edit_id',type=int)
    resolution.add_argument('--take',choices=['local','database'],required=True)
    history = sub.add_parser('history');history.add_argument('reaction_id');history.add_argument('--paper')
    export = sub.add_parser('export');add_filters(export);export.add_argument('--output',type=Path,required=True)
    file_cmd = sub.add_parser('file');file_cmd.add_argument('path');file_cmd.add_argument('--output',type=Path,required=True)
    assets_cmd = sub.add_parser('assets');assets_cmd.add_argument('--paper');assets_cmd.add_argument('--role')
    backup = sub.add_parser('backup');backup.add_argument('--output',type=Path,required=True)
    watch = sub.add_parser('watch');watch.add_argument('--interval',type=float,default=15)
    watch.add_argument('--stop-file',type=Path,default=HERE/'watch.stop')
    sub.add_parser('lan-primary')
    lan_export_cmd = sub.add_parser('lan-export');lan_export_cmd.add_argument('--output',type=Path,required=True)
    lan_import_cmd = sub.add_parser('lan-import');lan_import_cmd.add_argument('--snapshot','--bundle',dest='snapshot',type=Path,required=True)
    method_build = sub.add_parser('methods-build', help='Build a proposed, source-bound method migration bundle')
    method_build.add_argument('--policy', type=Path, default=HERE/'method_policy_v1.json')
    method_build.add_argument('--output', type=Path, required=True)
    method_import = sub.add_parser('methods-import', help='Validate and store a new immutable method registry version')
    method_import.add_argument('--input', type=Path, required=True)
    sub.add_parser('methods-status')
    sub.add_parser('methods-history')
    method_list = sub.add_parser('methods-list')
    method_list.add_argument('--include-proposed', action='store_true')
    method_list.add_argument('--paper')
    method_list.add_argument('--limit', type=int, default=100)
    for command in ('methods-export', 'methods-audit'):
        method_output = sub.add_parser(command)
        method_output.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    if hasattr(sys.stdout,'reconfigure'):
        sys.stdout.reconfigure(encoding='utf-8')
    try:
        if args.command == 'lan-import':
            with operation_lock(args.db):
                emit(lan_import(args.db,args.root,args.snapshot))
            return 0
        with operation_lock(args.db):
            con = connect(args.db,args.root)
        try:
            if args.command == 'watch':
                raise ValueError('Automatic watch was retired: staging data is submitted manually with `commit`')
            with operation_lock(args.db):
                if args.command in {'commit','sync'}:
                    emit(commit_staging(con,args.root))
                elif args.command=='status':
                    emit(stats(con))
                elif args.command=='verify':
                    result = verify(con);emit(result)
                    return 0 if result['ok'] else 1
                elif args.command=='methods-build':
                    bundle = method_registry.build(con, method_registry.load_json(args.policy))
                    method_registry.validate(bundle, con)
                    method_registry.write_new(args.output, bundle)
                    emit({'output':display_path(args.output,args.root),
                          'content_hash':method_registry.digest(bundle),
                          'counts':{k:len(bundle[k]) for k in method_registry.SECTIONS},
                          'source_review_performed':False})
                elif args.command=='methods-import':
                    assert_writable(con)
                    emit(method_registry.import_bundle(con, method_registry.load_json(args.input)))
                elif args.command=='methods-status':
                    emit(method_registry.status(con))
                elif args.command=='methods-list':
                    if args.limit < 1:
                        raise ValueError('--limit must be positive')
                    emit({'registry':method_registry.status(con),
                          'methods':method_registry.list_methods(con,args.include_proposed,args.paper,args.limit)})
                elif args.command=='methods-history':
                    emit([dict(r) for r in con.execute('SELECT version_id,content_hash,created_at FROM method_registry_versions ORDER BY created_at,version_id')])
                elif args.command in {'methods-export','methods-audit'}:
                    bundle = method_registry.active_bundle(con)
                    method_registry.write_new(args.output,
                        method_registry.report(bundle) if args.command=='methods-audit' else bundle,
                        markdown=args.command=='methods-audit')
                    emit({'output':display_path(args.output,args.root),
                          'registry':method_registry.status(con)})
                elif args.command=='conflicts':
                    emit([dict(r) for r in con.execute("SELECT * FROM edits WHERE status='conflict' ORDER BY id")])
                elif args.command=='show':
                    emit(loads(get_record(con,args.reaction_id,args.paper)['record_json']))
                elif args.command=='search':
                    emit([{k:r[k] for k in r.keys() if k!='record_json'} for r in select_records(con,args)])
                elif args.command=='edit':
                    row = loads(get_record(con,args.reaction_id,args.paper)['record_json'])
                    if args.record:
                        row = loads(args.record.read_text(encoding='utf-8-sig'))
                    else:
                        set_pointer(row,args.set[0],loads(args.set[1]))
                    emit(edit_record(con,args.root,args.reaction_id,row,args.paper))
                elif args.command=='resolve':
                    emit(resolve(con,args.root,args.edit_id,args.take))
                elif args.command=='lan-primary':
                    emit(lan_primary(con,args.root))
                elif args.command=='lan-export':
                    emit(lan_export(con,args.root,args.output))
                elif args.command=='assets':
                    clauses,values=[],[]
                    if args.paper:
                        clauses.append('(paper_key=? OR paper_key LIKE ?)')
                        values.extend([args.paper,'Molecular_Editing/papers/'+args.paper])
                    if args.role:
                        clauses.append('role=?');values.append(args.role)
                    sql='SELECT path,paper_key,role,media_type,size,sha256 FROM reaction_assets WHERE deleted=0'
                    if clauses: sql+=' AND '+' AND '.join(clauses)
                    emit([dict(row) for row in con.execute(sql+' ORDER BY paper_key,path',values)])
                elif args.command=='history':
                    sql = 'SELECT * FROM reaction_versions WHERE reaction_id=?'
                    values = [args.reaction_id]
                    if args.paper:
                        sql += ' AND paper_key=?';values.append(args.paper)
                    emit([dict(r) for r in con.execute(sql+' ORDER BY id',values)])
                elif args.command in {'export','file','backup'}:
                    if args.output.exists():
                        raise ValueError('Output exists; choose a new filename to preserve it')
                    try:
                        relative_output=args.output.resolve().relative_to(args.root.resolve())
                    except ValueError:
                        relative_output=Path()
                    if relative_output.parts and relative_output.parts[0] in DIRECTIONS:
                        raise ValueError('Choose an output outside the authoritative data directories')
                    args.output.parent.mkdir(parents=True,exist_ok=True)
                    if args.command=='export':
                        rows = select_records(con,args)
                        with args.output.open('x',encoding='utf-8',newline='\n') as handle:
                            for row in rows:
                                handle.write(row['record_json']+'\n')
                        emit({'output':display_path(args.output,args.root),'records':len(rows),'training_approval':False})
                    elif args.command=='file':
                        row = con.execute('''SELECT a.size,a.sha256,b.byte_size,b.compression,b.payload,b.sha256 AS blob_hash
                            FROM reaction_assets a JOIN file_blobs b ON b.sha256=a.sha256
                            WHERE a.path=? AND a.deleted=0''',(args.path,)).fetchone()
                        if row is None:
                            raise ValueError('No such stored reaction asset')
                        data=decoded_blob({'payload':row['payload'],'compression':row['compression'],
                                           'byte_size':row['byte_size'],'sha256':row['blob_hash']})
                        with args.output.open('xb') as handle:
                            handle.write(data)
                        emit({'output':display_path(args.output,args.root),'sha256':row['sha256']})
                    else:
                        # sqlite backup includes committed WAL content.
                        with args.output.open('xb'):
                            pass
                        target = sqlite3.connect(args.output)
                        try:
                            con.backup(target)
                        finally:
                            target.close()
                        emit({'backup':display_path(args.output,args.root)})
        finally:
            con.close()
        return 0
    except (OSError,ValueError,KeyError,IndexError,sqlite3.Error,RuntimeError) as exc:
        print(f'ERROR: {exc}',file=sys.stderr,flush=True)
        return 1


if __name__=='__main__':
    raise SystemExit(main())
