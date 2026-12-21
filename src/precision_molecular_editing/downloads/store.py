from __future__ import annotations

import json
import sqlite3
import uuid
from datetime import datetime, timezone
from pathlib import Path


def now():
    return datetime.now(timezone.utc).isoformat()


def encode(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


class Store:
    def __init__(self, root):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.path = self.root / "acquisition.sqlite3"
        with self.connect() as con:
            con.executescript("""
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS jobs (
                  id TEXT PRIMARY KEY, signature TEXT UNIQUE, created_at TEXT, updated_at TEXT,
                  status TEXT, control TEXT DEFAULT '', config TEXT, inputs TEXT, error TEXT DEFAULT '');
                CREATE TABLE IF NOT EXISTS papers (
                  id TEXT PRIMARY KEY, job_id TEXT REFERENCES jobs(id), work_key TEXT, data TEXT,
                  status TEXT, selected INTEGER DEFAULT 1, updated_at TEXT,
                  UNIQUE(job_id,work_key));
                CREATE TABLE IF NOT EXISTS triage_decisions (
                  paper_id TEXT PRIMARY KEY REFERENCES papers(id), status TEXT, updated_at TEXT);
                CREATE INDEX IF NOT EXISTS triage_status ON triage_decisions(status);
                CREATE TABLE IF NOT EXISTS events (
                  id INTEGER PRIMARY KEY, job_id TEXT, paper_id TEXT, time TEXT, stage TEXT, data TEXT);
                CREATE TABLE IF NOT EXISTS assets (
                  id TEXT PRIMARY KEY, paper_id TEXT REFERENCES papers(id), role TEXT, sha256 TEXT,
                  path TEXT, data TEXT, UNIQUE(paper_id,role,sha256));
            """)

    def connect(self):
        con = sqlite3.connect(self.path, timeout=30)
        con.row_factory = sqlite3.Row
        con.execute("PRAGMA foreign_keys=ON")
        return con

    def query(self, sql, params=()):
        with self.connect() as con:
            return [dict(r) for r in con.execute(sql, params)]

    def execute(self, sql, params=()):
        with self.connect() as con:
            con.execute(sql, params)

    def create_job(self, signature, cfg, inputs):
        jid = uuid.uuid4().hex[:16]
        self.execute("INSERT OR IGNORE INTO jobs(id,signature,created_at,updated_at,status,config,inputs) VALUES(?,?,?,?,?,?,?)",
                     (jid, signature, now(), now(), "queued", encode(cfg), encode(inputs)))
        return self.query("SELECT id FROM jobs WHERE signature=?", (signature,))[0]["id"]

    def job(self, jid):
        rows = self.query("SELECT * FROM jobs WHERE id=?", (jid,))
        if not rows:
            raise KeyError("任务不存在")
        row = rows[0]
        row["config"] = json.loads(row["config"])
        row["inputs"] = json.loads(row["inputs"])
        return row

    def snapshot_job_papers(self, jid):
        """Read job, papers, and assets from a single consistent SQLite transaction."""
        with self.connect() as con:
            job_row = con.execute("SELECT * FROM jobs WHERE id=?", (jid,)).fetchone()
            if not job_row:
                raise KeyError("任务不存在")
            job = dict(job_row)
            job["config"] = json.loads(job["config"])
            job["inputs"] = json.loads(job["inputs"])
            paper_rows = [dict(r) for r in con.execute("SELECT * FROM papers WHERE job_id=? ORDER BY rowid", (jid,))]
            by_paper = {}
            if paper_rows:
                asset_rows = [
                    dict(r)
                    for r in con.execute(
                        "SELECT a.* FROM assets a JOIN papers p ON a.paper_id=p.id WHERE p.job_id=? ORDER BY a.rowid",
                        (jid,),
                    )
                ]
                for asset in asset_rows:
                    asset["data"] = json.loads(asset["data"])
                    by_paper.setdefault(asset["paper_id"], []).append(asset)
            for row in paper_rows:
                row["data"] = json.loads(row["data"])
                row["assets"] = by_paper.get(row["id"], [])
            return job, paper_rows

    def update_job(self, jid, status, error=""):
        self.execute("UPDATE jobs SET status=?,error=?,updated_at=? WHERE id=?", (status, error, now(), jid))

    def add_paper(self, jid, key, data, selected=True):
        pid = uuid.uuid5(uuid.NAMESPACE_URL, jid + ":" + key).hex[:20]
        self.execute("INSERT OR IGNORE INTO papers VALUES(?,?,?,?,?,?,?)",
                     (pid, jid, key, encode(data), "queued" if selected else "candidate", int(selected), now()))
        return pid

    def papers(self, jid=None):
        sql, params = ("SELECT * FROM papers WHERE job_id=? ORDER BY rowid", (jid,)) if jid else ("SELECT * FROM papers ORDER BY rowid DESC", ())
        rows = self.query(sql, params)
        if not rows:
            return rows
        by_paper = {}
        if jid:
            asset_rows = self.query(
                "SELECT a.* FROM assets a JOIN papers p ON a.paper_id=p.id WHERE p.job_id=? ORDER BY a.rowid",
                (jid,),
            )
        else:
            asset_rows = self.query("SELECT * FROM assets ORDER BY rowid")
        for asset in asset_rows:
            asset["data"] = json.loads(asset["data"])
            by_paper.setdefault(asset["paper_id"], []).append(asset)
        for row in rows:
            row["data"] = json.loads(row["data"])
            row["assets"] = by_paper.get(row["id"], [])
        return rows

    def paper(self, pid):
        rows = self.query("SELECT * FROM papers WHERE id=?", (pid,))
        if not rows:
            raise KeyError("论文不存在")
        row = rows[0]
        row["data"] = json.loads(row["data"])
        row["assets"] = self.assets(pid)
        return row

    def update_paper(self, pid, data, status):
        self.execute("UPDATE papers SET data=?,status=?,updated_at=? WHERE id=?", (encode(data), status, now(), pid))

    def decide_in_tx(self, con, paper_id, job_id, data, result, *, selected, status, timestamp, event="triage_decision"):
        con.execute("UPDATE papers SET data=?,selected=?,status=?,updated_at=? WHERE id=?",
                    (encode(data), int(selected), status, timestamp, paper_id))
        con.execute("INSERT OR REPLACE INTO triage_decisions VALUES(?,?,?)",
                    (paper_id, result["status"], timestamp))
        con.execute("INSERT INTO events(job_id,paper_id,time,stage,data) VALUES(?,?,?,?,?)",
                    (job_id, paper_id, timestamp, event, encode(result)))

    def decide(self, paper, result, *, selected, status, event="triage_decision"):
        data = dict(paper["data"])
        previous = data.get("triage", {})
        data["triage"] = result
        if previous.get("status") in ("pre_auto_approved", "human_approved"):
            data["pre_triage"] = previous
        timestamp = now()
        with self.connect() as con:
            self.decide_in_tx(con, paper["id"], paper["job_id"], data, result,
                              selected=selected, status=status, timestamp=timestamp, event=event)

    def event(self, jid, stage, data, pid=None):
        self.execute("INSERT INTO events(job_id,paper_id,time,stage,data) VALUES(?,?,?,?,?)", (jid, pid, now(), stage, encode(data)))

    def events(self, jid):
        rows = self.query("SELECT * FROM events WHERE job_id=? ORDER BY id DESC LIMIT 300", (jid,))
        for r in rows:
            r["data"] = json.loads(r["data"])
        return rows

    def add_asset(self, pid, role, sha, path, data):
        aid = uuid.uuid5(uuid.NAMESPACE_URL, pid + role + sha).hex
        self.execute("INSERT OR IGNORE INTO assets VALUES(?,?,?,?,?,?)", (aid, pid, role, sha, str(path), encode(data)))
        return aid

    def assets(self, pid):
        rows = self.query("SELECT * FROM assets WHERE paper_id=? ORDER BY rowid", (pid,))
        for r in rows:
            r["data"] = json.loads(r["data"])
        return rows
