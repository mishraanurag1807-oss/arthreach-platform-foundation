import json
import os
import re
import sqlite3
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Optional
from urllib.parse import urlsplit
from uuid import uuid4

COUNTRIES = ("Arnova", "Belmara", "Calduria")
CASES = "care_companion"
DASHBOARD = "command_view"
READ = ("admin", "lead", "field", "auditor")
WRITE = ("admin", "lead", "field")


class ApiError(Exception):
    def __init__(self, status, message):
        self.status = status
        self.message = message


@dataclass(frozen=True)
class Actor:
    id: str
    role: str
    country: Optional[str] = None


# Local demonstration identities. The server owns all role and country claims.
ACTORS = {
    "demo-admin": Actor(id="admin", role="admin"),
    "demo-arnova-lead": Actor(id="arna-lead", role="lead", country="Arnova"),
    "demo-arnova-auditor": Actor(id="arna-audit", role="auditor", country="Arnova"),
    "demo-belmara-field": Actor(id="bel-field", role="field", country="Belmara"),
    "demo-calduria-lead": Actor(id="cal-lead", role="lead", country="Calduria"),
}


@dataclass(frozen=True)
class Record:
    id: str
    country: str
    owning_app: str
    created_at: str
    created_by: str
    updated_at: str
    updated_by: str
    deleted_at: Optional[str]


@dataclass(frozen=True)
class Case(Record):
    status: str


@dataclass(frozen=True)
class CaseCount(Record):
    open_cases: int


SCHEMA = """
CREATE TABLE IF NOT EXISTS records (
    id TEXT PRIMARY KEY,
    country TEXT NOT NULL CHECK (country IN ('Arnova', 'Belmara', 'Calduria')),
    owning_app TEXT NOT NULL,
    created_at TEXT NOT NULL,
    created_by TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    updated_by TEXT NOT NULL,
    deleted_at TEXT,
    status TEXT,
    open_cases INTEGER,
    CHECK (
        (owning_app = 'care_companion' AND status IS NOT NULL
         AND status IN ('Open', 'Closed') AND open_cases IS NULL)
        OR
        (owning_app = 'command_view' AND status IS NULL
         AND open_cases IS NOT NULL AND open_cases >= 0)
    )
);
CREATE INDEX IF NOT EXISTS record_scope ON records (owning_app, country, deleted_at);
CREATE UNIQUE INDEX IF NOT EXISTS one_count_per_country
    ON records (country) WHERE owning_app = 'command_view';
CREATE TABLE IF NOT EXISTS audit (
    id INTEGER PRIMARY KEY,
    actor TEXT NOT NULL,
    action TEXT NOT NULL,
    entity_type TEXT NOT NULL,
    record_id TEXT NOT NULL REFERENCES records(id),
    timestamp TEXT NOT NULL
);
"""


def now():
    return datetime.now(timezone.utc).isoformat()


def connect():
    db = sqlite3.connect(os.getenv("ARTHREACH_DB", "arthreach.sqlite3"))
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys = ON")
    return db


@contextmanager
def transaction():
    with closing(connect()) as db, db:
        # Acquire the writer lock before reading state that a write depends on.
        db.execute("BEGIN IMMEDIATE")
        yield db


def insert_record(db, record_id, country, app_name, actor, timestamp,
                  status=None, open_cases=None):
    db.execute("""
        INSERT INTO records (id, country, owning_app, created_at, created_by,
                             updated_at, updated_by, status, open_cases)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
    """, (record_id, country, app_name, timestamp, actor,
          timestamp, actor, status, open_cases))


def initialize():
    with closing(connect()) as db:
        db.executescript(SCHEMA)
    with transaction() as db:
        for country in COUNTRIES:
            if not db.execute("SELECT 1 FROM records WHERE id = ?", (country,)).fetchone():
                insert_record(db, country, country, DASHBOARD, "system", now(), open_cases=0)


def scope(actor, app_name, roles):
    """Return a parameterized SQL predicate shared by both applications."""
    if actor.role not in roles:
        raise ApiError(403, "Role cannot perform this operation")
    predicate = "owning_app = ? AND deleted_at IS NULL"
    if actor.role == "admin":
        return predicate, (app_name,)
    return predicate + " AND country = ?", (app_name, actor.country)


def public_record(row, app_name):
    record = dict(row)
    if app_name == CASES:
        del record["open_cases"]
        return asdict(Case(**record))
    del record["status"]
    return asdict(CaseCount(**record))


def list_records(actor, app_name):
    where, args = scope(actor, app_name, READ)
    with closing(connect()) as db:
        return [public_record(row, app_name) for row in db.execute(
            f"SELECT * FROM records WHERE {where} ORDER BY country, id", args)]


def audit(db, actor, action, entity_type, record_id, timestamp):
    db.execute("""
        INSERT INTO audit (actor, action, entity_type, record_id, timestamp)
        VALUES (?, ?, ?, ?, ?)
    """, (actor, action, entity_type, record_id, timestamp))


@dataclass(frozen=True)
class CaseChanged:
    case_id: str
    country: str
    status: str
    actor_id: str
    timestamp: str


def update_case_count(db, event: CaseChanged):
    """Command View consumes case changes in the same local transaction."""
    updated = db.execute("""
        UPDATE records
        SET open_cases = (
            SELECT COUNT(*) FROM records
            WHERE owning_app = ? AND country = ? AND deleted_at IS NULL AND status = 'Open'
        ), updated_at = ?, updated_by = ?
        WHERE owning_app = ? AND id = ? AND deleted_at IS NULL
    """, (CASES, event.country, event.timestamp, event.actor_id, DASHBOARD, event.country))
    if updated.rowcount != 1:
        raise ApiError(500, "Country count projection is missing")
    audit(db, event.actor_id, "refresh", "CaseCount", event.country, event.timestamp)


def create_case(country, actor):
    where, args = scope(actor, CASES, WRITE)
    if country not in COUNTRIES:
        raise ApiError(422, "A supported country is required")
    if actor.role != "admin" and actor.country != country:
        raise ApiError(403, "Country outside actor scope")
    with transaction() as db:
        record_id, timestamp = str(uuid4()), now()
        insert_record(db, record_id, country, CASES, actor.id, timestamp, status="Open")
        audit(db, actor.id, "create", "Case", record_id, timestamp)
        update_case_count(db, CaseChanged(case_id=record_id, country=country,
                                         status="Open", actor_id=actor.id, timestamp=timestamp))
        row = db.execute(f"SELECT * FROM records WHERE {where} AND id = ?",
                         (*args, record_id)).fetchone()
        return public_record(row, CASES)


def close_case(case_id, actor):
    where, args = scope(actor, CASES, WRITE)
    with transaction() as db:
        query = f"SELECT * FROM records WHERE {where} AND id = ?"
        params = (*args, case_id)
        case = db.execute(query, params).fetchone()
        if case is None:
            raise ApiError(404, "Case not found")
        if case["status"] == "Open":
            timestamp = now()
            db.execute(f"""
                UPDATE records SET status = 'Closed', updated_at = ?, updated_by = ?
                WHERE {where} AND id = ?
            """, (timestamp, actor.id, *params))
            audit(db, actor.id, "close", "Case", case_id, timestamp)
            update_case_count(db, CaseChanged(case_id=case_id, country=case["country"],
                                             status="Closed", actor_id=actor.id,
                                             timestamp=timestamp))
            case = db.execute(query, params).fetchone()
        return public_record(case, CASES)


class Handler(BaseHTTPRequestHandler):
    def send_json(self, status, body):
        data = json.dumps(body).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        if status == 401:
            self.send_header("WWW-Authenticate", "Bearer")
        self.end_headers()
        self.wfile.write(data)

    def actor(self):
        scheme, _, token = self.headers.get("Authorization", "").partition(" ")
        actor = ACTORS.get(token) if scheme.lower() == "bearer" else None
        if actor is None:
            raise ApiError(401, "Valid bearer token required")
        return actor

    def read_country(self):
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if not 0 < size <= 4096:
                raise ValueError
            body = json.loads(self.rfile.read(size))
        except ValueError:
            raise ApiError(400, "Expected a JSON body of up to 4096 bytes")
        if not isinstance(body, dict):
            raise ApiError(422, "Expected a JSON object")
        return body.get("country")

    def route(self):
        path = urlsplit(self.path).path
        if self.command == "GET":
            if path == "/openapi.json":
                return 200, json.loads(Path(__file__).with_name("openapi.json").read_text())
            if path == "/cases":
                return 200, list_records(self.actor(), CASES)
            if path == "/case-counts":
                return 200, list_records(self.actor(), DASHBOARD)
        if self.command == "POST":
            if path == "/cases":
                actor = self.actor()
                return 201, create_case(self.read_country(), actor)
            match = re.fullmatch(r"/cases/([^/]+)/close", path)
            if match:
                return 200, close_case(match[1], self.actor())
        raise ApiError(404, "Route not found")

    def handle_api(self):
        try:
            status, body = self.route()
        except ApiError as error:
            status, body = error.status, {"detail": error.message}
        self.send_json(status, body)

    do_GET = do_POST = handle_api


if __name__ == "__main__":
    initialize()
    with ThreadingHTTPServer(("127.0.0.1", 8000), Handler) as server:
        print("Listening on http://127.0.0.1:8000")
        server.serve_forever()
