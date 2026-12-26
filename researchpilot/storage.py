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

    def create_study(self, request: StudyRequest) -> str:
        study_id = uuid4().hex[:16]
        with self.connect() as db:
            db.execute("INSERT INTO studies(id,status,request,created) VALUES (?, 'queued', ?, ?)",
                       (study_id, request.model_dump_json(), now()))
        return study_id

    def study(self, study_id: str) -> dict | None:
        with self.connect() as db:
            row = db.execute("SELECT * FROM studies WHERE id=?", (study_id,)).fetchone()
        return self.decode_study(row) if row else None

    def studies(self) -> list[dict]:
        with self.connect() as db:
            rows = db.execute("SELECT * FROM studies ORDER BY created DESC LIMIT 50").fetchall()
        return [self.decode_study(row) for row in rows]

    @staticmethod
    def decode_study(row: sqlite3.Row) -> dict:
        return {**dict(row), "request": json.loads(row["request"]), "result": json.loads(row["result"])}

    def update_study(self, study_id: str, **fields) -> None:
        with self.connect() as db:
            row = db.execute("SELECT status,result FROM studies WHERE id=?", (study_id,)).fetchone()
            if row is None:
                return
            result = json.loads(row["result"])
            status = fields.pop("status", row["status"])
            result.update(fields)
            db.execute("UPDATE studies SET status=?, result=? WHERE id=?",
                       (status, json.dumps(result, ensure_ascii=False), study_id))

    def recover_studies(self) -> list[str]:
        with self.connect() as db:
            rows = db.execute("SELECT id FROM studies WHERE status IN ('queued','running')").fetchall()
        ids = [row["id"] for row in rows]
        for study_id in ids:
            self.update_study(study_id, status="interrupted")
            self.event(study_id, "interrupted", "服务重启前任务尚未完成，可用原条件重新运行。")
        return ids

    def event(self, study_id: str, step: str, message: str) -> None:
        with self.connect() as db:
            db.execute("INSERT INTO events(study_id, step, message, created) VALUES (?, ?, ?, ?)",
                       (study_id, step, message, now()))

    def events(self, study_id: str, after: int = 0) -> list[dict]:
        with self.connect() as db:
            rows = db.execute("SELECT * FROM events WHERE study_id=? AND id>? ORDER BY id", (study_id, after)).fetchall()
        return [dict(row) for row in rows]
