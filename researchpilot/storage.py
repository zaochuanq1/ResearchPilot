import json
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4

from .schema import Fragment, Paper, StudyRequest, now


class Store:
    def __init__(self, directory: Path):
        self.directory = directory.resolve()
        self.directory.mkdir(parents=True, exist_ok=True)
        self.files = self.directory / "papers"
        self.files.mkdir(exist_ok=True)
        with self.connect() as db:
            db.executescript("""
                PRAGMA journal_mode = WAL;
                CREATE TABLE IF NOT EXISTS papers (
                    id TEXT PRIMARY KEY, payload TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS fragments (
                    id TEXT PRIMARY KEY, paper_id TEXT NOT NULL REFERENCES papers(id),
                    payload TEXT NOT NULL, embedding TEXT, vector_key TEXT
                );
                CREATE INDEX IF NOT EXISTS fragments_paper ON fragments(paper_id);
                CREATE TABLE IF NOT EXISTS studies (
                    id TEXT PRIMARY KEY, status TEXT NOT NULL, request TEXT NOT NULL,
                    result TEXT NOT NULL DEFAULT '{}', created TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, study_id TEXT NOT NULL REFERENCES studies(id),
                    step TEXT NOT NULL, message TEXT NOT NULL, created TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS events_study ON events(study_id, id);
                CREATE TABLE IF NOT EXISTS mcp_servers (
                    id TEXT PRIMARY KEY, payload TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS model_connections (
                    id TEXT PRIMARY KEY, payload TEXT NOT NULL, secret BLOB NOT NULL
                );
                CREATE TABLE IF NOT EXISTS model_calls (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    connection_id TEXT NOT NULL REFERENCES model_connections(id) ON DELETE CASCADE,
                    created TEXT NOT NULL, payload TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS figure_analyses (
                    id TEXT PRIMARY KEY, paper_id TEXT NOT NULL REFERENCES papers(id), payload TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS runtime_settings (id INTEGER PRIMARY KEY CHECK(id=1), secret BLOB NOT NULL);
                CREATE TABLE IF NOT EXISTS document_enrichments (
                    paper_id TEXT PRIMARY KEY REFERENCES papers(id), payload TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS parser_configs (engine TEXT PRIMARY KEY,payload TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS parser_runs (id TEXT PRIMARY KEY,paper_id TEXT NOT NULL REFERENCES papers(id),payload TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS source_states (provider TEXT PRIMARY KEY, payload TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS report_versions (
                    id TEXT PRIMARY KEY, study_id TEXT NOT NULL REFERENCES studies(id),
                    created TEXT NOT NULL, content TEXT NOT NULL, status TEXT NOT NULL
                );
            """)

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.directory / "researchpilot.sqlite", timeout=10)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys = ON")
        try:
            with db:
                yield db
        finally:
            db.close()

    def put_paper(self, paper: Paper) -> None:
        with self.connect() as db:
            db.execute("INSERT INTO papers VALUES (?, ?) ON CONFLICT(id) DO UPDATE SET payload=excluded.payload",
                       (paper.id, paper.model_dump_json()))

    def paper(self, paper_id: str) -> Paper | None:
        with self.connect() as db:
            row = db.execute("SELECT payload FROM papers WHERE id=?", (paper_id,)).fetchone()
        return Paper.model_validate_json(row["payload"]) if row else None

    def papers(self) -> list[Paper]:
        with self.connect() as db:
            rows = db.execute("SELECT payload FROM papers ORDER BY rowid DESC").fetchall()
        return [Paper.model_validate_json(row["payload"]) for row in rows]

    def set_index(self, paper: Paper, fragments: list[Fragment]) -> None:
        with self.connect() as db:
            db.execute("INSERT INTO papers VALUES (?, ?) ON CONFLICT(id) DO UPDATE SET payload=excluded.payload",
                       (paper.id, paper.model_dump_json()))
            db.execute("DELETE FROM fragments WHERE paper_id=?", (paper.id,))
            db.executemany("INSERT INTO fragments(id, paper_id, payload) VALUES (?, ?, ?)",
                           [(fragment.id, paper.id, fragment.model_dump_json()) for fragment in fragments])

    def fragment(self, evidence_id: str) -> Fragment | None:
        with self.connect() as db:
            row = db.execute('SELECT payload FROM fragments WHERE id=?', (evidence_id,)).fetchone()
        return Fragment.model_validate_json(row['payload']) if row else None

    def fragments(self, paper_ids: list[str]) -> list[tuple[Fragment, list[float] | None, str | None]]:
        if not paper_ids:
            return []
        placeholders = ",".join("?" for _ in paper_ids)
        with self.connect() as db:
            rows = db.execute(f"SELECT payload, embedding, vector_key FROM fragments WHERE paper_id IN ({placeholders}) ORDER BY rowid",
                              paper_ids).fetchall()
        return [(Fragment.model_validate_json(row["payload"]), json.loads(row["embedding"]) if row["embedding"] else None,
                 row["vector_key"]) for row in rows]

    def save_vectors(self, vectors: list[tuple[str, list[float]]], vector_key: str) -> None:
        with self.connect() as db:
            db.executemany("UPDATE fragments SET embedding=?, vector_key=? WHERE id=?",
                           [(json.dumps(vector), vector_key, fragment_id) for fragment_id, vector in vectors])

    def append_evidence(self, fragments: list[Fragment]) -> None:
        """Keep existing evidence IDs and vectors unless that evidence's content changes."""
        with self.connect() as db:
            db.executemany("""INSERT INTO fragments(id,paper_id,payload) VALUES (?,?,?)
                ON CONFLICT(id) DO UPDATE SET payload=excluded.payload,embedding=NULL,vector_key=NULL
                WHERE fragments.payload != excluded.payload""",
                [(f.id, f.paper_id, f.model_dump_json()) for f in fragments])

    def enrichment(self, paper_id: str) -> dict | None:
        with self.connect() as db:
            row = db.execute("SELECT payload FROM document_enrichments WHERE paper_id=?", (paper_id,)).fetchone()
        return json.loads(row["payload"]) if row else None

    def save_enrichment(self, paper_id: str, payload: dict) -> None:
        with self.connect() as db:
            db.execute("INSERT INTO document_enrichments VALUES (?,?) ON CONFLICT(paper_id) DO UPDATE SET payload=excluded.payload",
                       (paper_id, json.dumps(payload, ensure_ascii=False)))

    def create_study(self, request: StudyRequest) -> str:
        study_id = uuid4().hex[:16]
        with self.connect() as db:
            db.execute("INSERT INTO studies(id,status,request,created) VALUES (?, 'queued', ?, ?)",
                       (study_id, request.model_dump_json(), now()))
        return study_id

    def study(self, study_id: str) -> dict | None:
        with self.connect() as db:
            row = db.execute("SELECT studies.*, (SELECT MAX(created) FROM events WHERE study_id=studies.id) AS updated_at FROM studies WHERE id=?", (study_id,)).fetchone()
        return self.decode_study(row) if row else None

    def studies(self) -> list[dict]:
        with self.connect() as db:
            rows = db.execute("SELECT studies.*, (SELECT MAX(created) FROM events WHERE study_id=studies.id) AS updated_at FROM studies ORDER BY created DESC LIMIT 50").fetchall()
        return [self.decode_study(row) for row in rows]

    @staticmethod
    def decode_study(row: sqlite3.Row) -> dict:
        return {**dict(row), "updated_at": row["updated_at"] or row["created"],
                "request": json.loads(row["request"]), "result": json.loads(row["result"])}

    def update_study(self, study_id: str, **fields) -> None:
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT status,result FROM studies WHERE id=?", (study_id,)).fetchone()
            if row is None:
                return
            result = json.loads(row["result"])
            status = fields.pop("status", row["status"])
            result.update(fields)
            db.execute("UPDATE studies SET status=?, result=? WHERE id=?",
                       (status, json.dumps(result, ensure_ascii=False), study_id))

    def mutate_study_result(self, study_id: str, updater) -> dict:
        """Atomically merge disjoint worker checkpoints, audit rows and completed papers."""
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT result FROM studies WHERE id=?", (study_id,)).fetchone()
            if row is None:
                raise KeyError(study_id)
            result = json.loads(row["result"])
            updater(result)
            db.execute("UPDATE studies SET result=? WHERE id=?", (json.dumps(result, ensure_ascii=False), study_id))
            return result

    def recover_studies(self) -> list[str]:
        with self.connect() as db:
            rows = db.execute("SELECT id FROM studies WHERE status IN ('queued','running')").fetchall()
        ids = [row["id"] for row in rows]
        for study_id in ids:
            self.update_study(study_id, status="interrupted")
            self.event(study_id, "interrupted", "服务重启前任务尚未完成，可用原条件重新运行。")
        return ids

    def edit_waiting_plan(self,study_id,plan):
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            row=db.execute("SELECT result FROM studies WHERE id=? AND status='waiting_plan'",(study_id,)).fetchone()
            if row is None:return False
            result=json.loads(row['result'])
            result.setdefault('plan_history',[]).append({'at':now(),'plan':result.get('plan'),'reason':'user_edit'})
            result['plan']=plan
            db.execute('UPDATE studies SET result=? WHERE id=?',(json.dumps(result,ensure_ascii=False),study_id))
        return True

    def claim_study(self, study_id: str, expected: str, **fields) -> bool:
        """Claim a persisted stage once, including concurrent confirmation requests."""
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT result FROM studies WHERE id=? AND status=?", (study_id, expected)).fetchone()
            if row is None:
                return False
            result = json.loads(row["result"])
            result.update(fields)
            db.execute("UPDATE studies SET status='queued',result=? WHERE id=?",
                       (json.dumps(result, ensure_ascii=False), study_id))
        return True

    def event(self, study_id: str, step: str, message: str) -> None:
        with self.connect() as db:
            db.execute("INSERT INTO events(study_id, step, message, created) VALUES (?, ?, ?, ?)",
                       (study_id, step, message, now()))

    def events(self, study_id: str, after: int = 0) -> list[dict]:
        with self.connect() as db:
            rows = db.execute("SELECT * FROM events WHERE study_id=? AND id>? ORDER BY id", (study_id, after)).fetchall()
        return [dict(row) for row in rows]
