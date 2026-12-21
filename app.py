#!/usr/bin/env python3
"""Calisthenics Progress Tracker - backend.

Run:   python3 app.py [port]          (default port 8000, or $PORT)
Open:  http://127.0.0.1:8000

Zero dependencies (Python 3.8+ standard library only). Data lives in
tracker.db next to this file (override with $TRACKER_DB). The file is
created, along with its schema, on first run.

Layout of this file (each block is independent, so you can lift any of
them out when migrating):
  1. Config & errors
  2. Database layer   (connect, schema)
  3. Validation helpers
  4. Repository       (all SQL; returns plain dicts)
  5. Backup           (export_all / import_all)
  6. API routes       (thin: parse -> repository -> JSON)
  7. HTTP server      (serves index.html + dispatches /api/*)
"""
import json
import os
import re
import sqlite3
import sys
from contextlib import contextmanager
from datetime import date, datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

# --------------------------------------------------------------------------
# 1. Config & errors
# --------------------------------------------------------------------------
BASE_DIR = Path(__file__).resolve().parent
DB_PATH = Path(os.environ.get("TRACKER_DB", BASE_DIR / "tracker.db"))
INDEX_PATH = BASE_DIR / "index.html"
HOST = os.environ.get("HOST", "127.0.0.1")
MAX_BODY = 25 * 1024 * 1024  # 25 MB, plenty for a JSON backup
BACKUP_VERSION = 2


class ApiError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status
        self.message = message


# --------------------------------------------------------------------------
# 2. Database layer
# --------------------------------------------------------------------------
SCHEMA = """
CREATE TABLE IF NOT EXISTS skills (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    name            TEXT NOT NULL,
    category        TEXT NOT NULL DEFAULT '',
    best_pr         TEXT NOT NULL DEFAULT '',
    status          TEXT NOT NULL DEFAULT 'training' CHECK (status IN ('training', 'mastered')),
    last_trained_at TEXT,
    created_at      TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS progressions (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    skill_id  INTEGER NOT NULL REFERENCES skills(id) ON DELETE CASCADE,
    name      TEXT NOT NULL,
    completed INTEGER NOT NULL DEFAULT 0 CHECK (completed IN (0, 1)),
    position  INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS exercises (
    id       INTEGER PRIMARY KEY AUTOINCREMENT,
    skill_id INTEGER NOT NULL REFERENCES skills(id) ON DELETE CASCADE,
    name     TEXT NOT NULL COLLATE NOCASE,
    UNIQUE (skill_id, name)
);

CREATE TABLE IF NOT EXISTS workout_logs (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    skill_id      INTEGER NOT NULL REFERENCES skills(id) ON DELETE CASCADE,
    exercise_id   INTEGER REFERENCES exercises(id) ON DELETE SET NULL,
    exercise_name TEXT NOT NULL DEFAULT '',
    sets          INTEGER NOT NULL DEFAULT 1,
    amount        REAL NOT NULL DEFAULT 0,
    unit          TEXT NOT NULL DEFAULT 'reps' CHECK (unit IN ('reps', 'sec')),
    weight        REAL NOT NULL DEFAULT 0,
    rpe           REAL,
    notes         TEXT NOT NULL DEFAULT '',
    logged_at     TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS skill_notes (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    skill_id   INTEGER NOT NULL REFERENCES skills(id) ON DELETE CASCADE,
    kind       TEXT NOT NULL DEFAULT 'note' CHECK (kind IN ('note', 'warning')),
    text       TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE INDEX IF NOT EXISTS idx_prog_skill  ON progressions(skill_id, position);
CREATE INDEX IF NOT EXISTS idx_ex_skill    ON exercises(skill_id);
CREATE INDEX IF NOT EXISTS idx_logs_skill  ON workout_logs(skill_id, logged_at);
CREATE INDEX IF NOT EXISTS idx_notes_skill ON skill_notes(skill_id);
PRAGMA user_version = 2;
"""


@contextmanager
def db():
    """One connection per request; foreign keys on; commit/rollback handled."""
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db():
    with db() as conn:
        conn.executescript(SCHEMA)
        # migrate databases created by v1 (no best_pr column)
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(skills)")}
        if "best_pr" not in cols:
            conn.execute("ALTER TABLE skills ADD COLUMN best_pr TEXT NOT NULL DEFAULT ''")
        for r in conn.execute("SELECT id FROM skills").fetchall():
            sync_status(conn, r["id"])


def rows(conn, sql, args=()):
    return [dict(r) for r in conn.execute(sql, args)]


# --------------------------------------------------------------------------
# 3. Validation helpers
# --------------------------------------------------------------------------
def clean_text(value, field, required=False, max_len=200):
    value = "" if value is None else str(value).strip()
    if required and not value:
        raise ApiError(400, f"{field} is required.")
    if len(value) > max_len:
        raise ApiError(400, f"{field} is too long (max {max_len} characters).")
    return value


def clean_num(value, field, lo, hi, default=None, integer=False):
    if value is None or value == "":
        return default
    try:
        n = float(value)
    except (TypeError, ValueError):
        raise ApiError(400, f"{field} must be a number.")
    if not (lo <= n <= hi):  # also rejects NaN
        raise ApiError(400, f"{field} must be between {lo} and {hi}.")
    return int(n) if integer else n


def clean_date(value, field="Date"):
    if value in (None, ""):
        return date.today().isoformat()
    try:
        return date.fromisoformat(str(value)[:10]).isoformat()
    except ValueError:
        raise ApiError(400, f"{field} must look like YYYY-MM-DD.")


def clean_choice(value, field, choices, default):
    value = default if value in (None, "") else value
    if value not in choices:
        raise ApiError(400, f"{field} must be one of: {', '.join(choices)}.")
    return value


def now_iso():
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


# --------------------------------------------------------------------------
# 4. Repository (all SQL lives here)
# --------------------------------------------------------------------------
def _group(items):
    out = {}
    for item in items:
        out.setdefault(item["skill_id"], []).append(item)
    return out


def _stats(progressions):
    total = len(progressions)
    done = sum(1 for p in progressions if p["completed"])
    return {"total": total, "done": done, "progress": round(100 * done / total) if total else 0}


def load_skills(conn, skill_id=None):
    """Every skill with its progressions, exercises, logs, notes and computed stats."""
    where = "WHERE skill_id = ?" if skill_id else ""
    args = (skill_id,) if skill_id else ()
    skills = rows(
        conn,
        "SELECT * FROM skills " + ("WHERE id = ? " if skill_id else "") + "ORDER BY id DESC",
        args,
    )
    progs = _group(rows(conn, f"SELECT * FROM progressions {where} ORDER BY position, id", args))
    exs = _group(rows(conn, f"SELECT * FROM exercises {where} ORDER BY name", args))
    logs = _group(rows(conn, f"SELECT * FROM workout_logs {where} ORDER BY logged_at DESC, id DESC", args))
    notes = _group(
        rows(conn, f"SELECT * FROM skill_notes {where} ORDER BY CASE kind WHEN 'warning' THEN 0 ELSE 1 END, id", args)
    )
    for s in skills:
        s["progressions"] = progs.get(s["id"], [])
        for p in s["progressions"]:
            p["completed"] = bool(p["completed"])
        s["exercises"] = exs.get(s["id"], [])
        s["logs"] = logs.get(s["id"], [])
        s["notes"] = notes.get(s["id"], [])
        s["stats"] = _stats(s["progressions"])
    return skills


def full_skill(conn, skill_id):
    found = load_skills(conn, skill_id)
    if not found:
        raise ApiError(404, "Skill not found.")
    return found[0]


def get_row(conn, table, row_id, label):
    row = conn.execute(f"SELECT * FROM {table} WHERE id = ?", (row_id,)).fetchone()
    if not row:
        raise ApiError(404, f"{label} not found.")
    return dict(row)


def sync_status(conn, skill_id):
    """Status is automatic: Mastered when every stage is done (and there is at least one), else Training."""
    total, done = conn.execute(
        "SELECT COUNT(*), COALESCE(SUM(completed), 0) FROM progressions WHERE skill_id = ?", (skill_id,)
    ).fetchone()
    status = "mastered" if total and done == total else "training"
    conn.execute("UPDATE skills SET status = ? WHERE id = ?", (status, skill_id))


def refresh_last_trained(conn, skill_id):
    conn.execute(
        "UPDATE skills SET last_trained_at = "
        "(SELECT MAX(logged_at) FROM workout_logs WHERE skill_id = ?) WHERE id = ?",
        (skill_id, skill_id),
    )


def resolve_exercise(conn, skill_id, name):
    """Find-or-create an exercise by name (case-insensitive). Returns (id, canonical_name)."""
    if not name:
        return None, ""
    row = conn.execute("SELECT id, name FROM exercises WHERE skill_id = ? AND name = ?", (skill_id, name)).fetchone()
    if row:
        return row["id"], row["name"]
    cur = conn.execute("INSERT INTO exercises (skill_id, name) VALUES (?, ?)", (skill_id, name))
    return cur.lastrowid, name


def parse_log(d):
    return {
        "exercise": clean_text(d.get("exercise"), "Exercise", max_len=120),
        "sets": clean_num(d.get("sets"), "Sets", 1, 99, default=1, integer=True),
        "amount": _require_amount(d.get("amount")),
        "unit": clean_choice(d.get("unit"), "Unit", ("reps", "sec"), "reps"),
        "weight": clean_num(d.get("weight"), "Added weight", 0, 1000, default=0),
        "rpe": clean_num(d.get("rpe"), "RPE", 0, 10, default=None),
        "notes": clean_text(d.get("notes"), "Notes", max_len=500),
        "logged_at": clean_date(d.get("logged_at")),
    }


def _require_amount(value):
    n = clean_num(value, "Reps / seconds", 0, 100000, default=None)
    if n is None or n <= 0:
        raise ApiError(400, "Reps / seconds must be greater than 0.")
    return n


def insert_log(conn, skill_id, parsed):
    ex_id, ex_name = resolve_exercise(conn, skill_id, parsed["exercise"])
    conn.execute(
        "INSERT INTO workout_logs (skill_id, exercise_id, exercise_name, sets, amount, unit, weight, rpe, notes, logged_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (skill_id, ex_id, ex_name, parsed["sets"], parsed["amount"], parsed["unit"],
         parsed["weight"], parsed["rpe"], parsed["notes"], parsed["logged_at"]),
    )


# --------------------------------------------------------------------------
# 5. Backup (portable JSON, no database ids)
# --------------------------------------------------------------------------
def export_all(conn):
    out = []
    for s in load_skills(conn):
        out.append({
            "name": s["name"],
            "category": s["category"],
            "best_pr": s["best_pr"],
            "status": s["status"],
            "last_trained_at": s["last_trained_at"],
            "created_at": s["created_at"],
            "progressions": [{"name": p["name"], "completed": p["completed"]} for p in s["progressions"]],
            "exercises": [e["name"] for e in s["exercises"]],
            "logs": [
                {k: l[k] for k in ("exercise_name", "sets", "amount", "unit", "weight", "rpe", "notes", "logged_at")}
                for l in reversed(s["logs"])
            ],
            "notes": [{"kind": n["kind"], "text": n["text"], "created_at": n["created_at"]} for n in s["notes"]],
        })
    return {"app": "calisthenics-tracker", "version": BACKUP_VERSION, "exported_at": now_iso(), "skills": out}


def import_all(conn, data, mode):
    if not isinstance(data, dict) or not isinstance(data.get("skills"), list):
        raise ApiError(400, 'Invalid backup: expected an object with a "skills" list.')
    if mode not in ("replace", "merge"):
        raise ApiError(400, 'mode must be "replace" or "merge".')
    if mode == "replace":
        conn.execute("DELETE FROM skills")  # cascades to every child table
    for sk in data["skills"]:
        if not isinstance(sk, dict):
            raise ApiError(400, "Invalid backup: each skill must be an object.")
        cur = conn.execute(
            "INSERT INTO skills (name, category, best_pr, created_at) VALUES (?, ?, ?, ?)",
            (clean_text(sk.get("name"), "Skill name", required=True, max_len=120),
             clean_text(sk.get("category"), "Category", max_len=60),
             clean_text(sk.get("best_pr"), "Best PR", max_len=80),
             clean_text(sk.get("created_at"), "created_at", max_len=40) or now_iso()),
        )
        sid = cur.lastrowid
        for pos, p in enumerate(sk.get("progressions") or []):
            conn.execute(
                "INSERT INTO progressions (skill_id, name, completed, position) VALUES (?, ?, ?, ?)",
                (sid, clean_text(p.get("name"), "Progression", required=True, max_len=160),
                 1 if p.get("completed") else 0, pos),
            )
        for name in sk.get("exercises") or []:
            resolve_exercise(conn, sid, clean_text(name, "Exercise", max_len=120))
        for l in sk.get("logs") or []:
            parsed = parse_log({**l, "exercise": l.get("exercise_name", l.get("exercise"))})
            insert_log(conn, sid, parsed)
        for n in sk.get("notes") or []:
            conn.execute(
                "INSERT INTO skill_notes (skill_id, kind, text, created_at) VALUES (?, ?, ?, ?)",
                (sid, clean_choice(n.get("kind"), "Note type", ("note", "warning"), "note"),
                 clean_text(n.get("text"), "Note", required=True, max_len=1000),
                 clean_text(n.get("created_at"), "created_at", max_len=40) or now_iso()),
            )
        sync_status(conn, sid)  # old backups may carry a manual status; it is recomputed
        refresh_last_trained(conn, sid)
        if not conn.execute("SELECT last_trained_at FROM skills WHERE id = ?", (sid,)).fetchone()[0] and sk.get("last_trained_at"):
            conn.execute("UPDATE skills SET last_trained_at = ? WHERE id = ?", (clean_date(sk["last_trained_at"]), sid))
    return {"imported": len(data["skills"]), "mode": mode}


# --------------------------------------------------------------------------
# 6. API routes. Handlers take (conn, body, **ids) -> (status, payload).
#    Every mutation under a skill returns the full, refreshed skill.
# --------------------------------------------------------------------------
ROUTES = []


def route(method, path):
    rx = re.compile("^" + re.sub(r"<(\w+)>", r"(?P<\1>\\d+)", path) + "$")

    def deco(fn):
        ROUTES.append((method, rx, fn))
        return fn
    return deco


# ---- skills
@route("GET", "/api/skills")
def api_list_skills(conn, body):
    return 200, {"skills": load_skills(conn)}


@route("POST", "/api/skills")
def api_create_skill(conn, body):
    cur = conn.execute(
        "INSERT INTO skills (name, category, best_pr) VALUES (?, ?, ?)",
        (clean_text(body.get("name"), "Skill name", required=True, max_len=120),
         clean_text(body.get("category"), "Category", max_len=60),
         clean_text(body.get("best_pr"), "Best PR", max_len=80)),
    )
    return 201, full_skill(conn, cur.lastrowid)


@route("PUT", "/api/skills/<sid>")
def api_update_skill(conn, body, sid):
    cur = get_row(conn, "skills", sid, "Skill")
    conn.execute(
        "UPDATE skills SET name = ?, category = ?, best_pr = ? WHERE id = ?",
        (clean_text(body.get("name", cur["name"]), "Skill name", required=True, max_len=120),
         clean_text(body.get("category", cur["category"]), "Category", max_len=60),
         clean_text(body.get("best_pr", cur["best_pr"]), "Best PR", max_len=80),
         sid),
    )
    return 200, full_skill(conn, sid)


@route("DELETE", "/api/skills/<sid>")
def api_delete_skill(conn, body, sid):
    get_row(conn, "skills", sid, "Skill")
    conn.execute("DELETE FROM skills WHERE id = ?", (sid,))
    return 200, {"ok": True}


# ---- progressions
@route("POST", "/api/skills/<sid>/progressions")
def api_add_progression(conn, body, sid):
    get_row(conn, "skills", sid, "Skill")
    pos = conn.execute("SELECT COALESCE(MAX(position), -1) + 1 FROM progressions WHERE skill_id = ?", (sid,)).fetchone()[0]
    conn.execute(
        "INSERT INTO progressions (skill_id, name, completed, position) VALUES (?, ?, 0, ?)",
        (sid, clean_text(body.get("name"), "Stage name", required=True, max_len=160), pos),
    )
    sync_status(conn, sid)
    return 201, full_skill(conn, sid)


@route("POST", "/api/skills/<sid>/progressions/reorder")
def api_reorder_progressions(conn, body, sid):
    get_row(conn, "skills", sid, "Skill")
    order = body.get("order")
    current = {r[0] for r in conn.execute("SELECT id FROM progressions WHERE skill_id = ?", (sid,))}
    if not isinstance(order, list) or set(order) != current or len(order) != len(current):
        raise ApiError(400, "order must list every stage id of this skill exactly once.")
    for pos, pid in enumerate(order):
        conn.execute("UPDATE progressions SET position = ? WHERE id = ?", (pos, pid))
    return 200, full_skill(conn, sid)


@route("PUT", "/api/progressions/<pid>")
def api_update_progression(conn, body, pid):
    cur = get_row(conn, "progressions", pid, "Stage")
    name = clean_text(body.get("name", cur["name"]), "Stage name", required=True, max_len=160)
    completed = 1 if body.get("completed", bool(cur["completed"])) else 0
    conn.execute("UPDATE progressions SET name = ?, completed = ? WHERE id = ?", (name, completed, pid))
    sync_status(conn, cur["skill_id"])
    return 200, full_skill(conn, cur["skill_id"])


@route("DELETE", "/api/progressions/<pid>")
def api_delete_progression(conn, body, pid):
    cur = get_row(conn, "progressions", pid, "Stage")
    conn.execute("DELETE FROM progressions WHERE id = ?", (pid,))
    sync_status(conn, cur["skill_id"])
    return 200, full_skill(conn, cur["skill_id"])


# ---- exercises
@route("POST", "/api/skills/<sid>/exercises")
def api_add_exercise(conn, body, sid):
    get_row(conn, "skills", sid, "Skill")
    resolve_exercise(conn, sid, clean_text(body.get("name"), "Exercise name", required=True, max_len=120))
    return 201, full_skill(conn, sid)


@route("PUT", "/api/exercises/<eid>")
def api_rename_exercise(conn, body, eid):
    cur = get_row(conn, "exercises", eid, "Exercise")
    name = clean_text(body.get("name"), "Exercise name", required=True, max_len=120)
    conn.execute("UPDATE exercises SET name = ? WHERE id = ?", (name, eid))
    conn.execute("UPDATE workout_logs SET exercise_name = ? WHERE exercise_id = ?", (name, eid))
    return 200, full_skill(conn, cur["skill_id"])


@route("DELETE", "/api/exercises/<eid>")
def api_delete_exercise(conn, body, eid):
    cur = get_row(conn, "exercises", eid, "Exercise")
    conn.execute("DELETE FROM exercises WHERE id = ?", (eid,))  # logs keep their exercise_name
    return 200, full_skill(conn, cur["skill_id"])


# ---- workout logs
@route("POST", "/api/skills/<sid>/logs")
def api_add_log(conn, body, sid):
    get_row(conn, "skills", sid, "Skill")
    insert_log(conn, sid, parse_log(body))
    refresh_last_trained(conn, sid)
    return 201, full_skill(conn, sid)


@route("PUT", "/api/logs/<lid>")
def api_update_log(conn, body, lid):
    cur = get_row(conn, "workout_logs", lid, "Log entry")
    merged = {**cur, "exercise": cur["exercise_name"], **body}
    parsed = parse_log(merged)
    ex_id, ex_name = resolve_exercise(conn, cur["skill_id"], parsed["exercise"])
    conn.execute(
        "UPDATE workout_logs SET exercise_id = ?, exercise_name = ?, sets = ?, amount = ?, unit = ?, "
        "weight = ?, rpe = ?, notes = ?, logged_at = ? WHERE id = ?",
        (ex_id, ex_name, parsed["sets"], parsed["amount"], parsed["unit"], parsed["weight"],
         parsed["rpe"], parsed["notes"], parsed["logged_at"], lid),
    )
    refresh_last_trained(conn, cur["skill_id"])
    return 200, full_skill(conn, cur["skill_id"])


@route("DELETE", "/api/logs/<lid>")
def api_delete_log(conn, body, lid):
    cur = get_row(conn, "workout_logs", lid, "Log entry")
    conn.execute("DELETE FROM workout_logs WHERE id = ?", (lid,))
    refresh_last_trained(conn, cur["skill_id"])
    return 200, full_skill(conn, cur["skill_id"])


# ---- notes & warnings
@route("POST", "/api/skills/<sid>/notes")
def api_add_note(conn, body, sid):
    get_row(conn, "skills", sid, "Skill")
    conn.execute(
        "INSERT INTO skill_notes (skill_id, kind, text) VALUES (?, ?, ?)",
        (sid, clean_choice(body.get("kind"), "Note type", ("note", "warning"), "note"),
         clean_text(body.get("text"), "Note", required=True, max_len=1000)),
    )
    return 201, full_skill(conn, sid)


@route("PUT", "/api/notes/<nid>")
def api_update_note(conn, body, nid):
    cur = get_row(conn, "skill_notes", nid, "Note")
    conn.execute(
        "UPDATE skill_notes SET kind = ?, text = ? WHERE id = ?",
        (clean_choice(body.get("kind", cur["kind"]), "Note type", ("note", "warning"), "note"),
         clean_text(body.get("text", cur["text"]), "Note", required=True, max_len=1000), nid),
    )
    return 200, full_skill(conn, cur["skill_id"])


@route("DELETE", "/api/notes/<nid>")
def api_delete_note(conn, body, nid):
    cur = get_row(conn, "skill_notes", nid, "Note")
    conn.execute("DELETE FROM skill_notes WHERE id = ?", (nid,))
    return 200, full_skill(conn, cur["skill_id"])


# ---- backup
@route("GET", "/api/export")
def api_export(conn, body):
    return 200, export_all(conn)


@route("POST", "/api/import")
def api_import(conn, body):
    return 200, import_all(conn, body.get("data"), body.get("mode", "replace"))


# --------------------------------------------------------------------------
# 7. HTTP server
# --------------------------------------------------------------------------
class Handler(BaseHTTPRequestHandler):
    server_version = "CalisthenicsTracker/1.0"

    def _send(self, status, body, ctype):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, status, payload):
        self._send(status, json.dumps(payload).encode("utf-8"), "application/json; charset=utf-8")

    def _read_body(self):
        length = int(self.headers.get("Content-Length") or 0)
        if length > MAX_BODY:
            raise ApiError(413, "Request body is too large.")
        if not length:
            return {}
        if "application/json" not in (self.headers.get("Content-Type") or ""):
            raise ApiError(415, "Send JSON with Content-Type: application/json.")
        try:
            body = json.loads(self.rfile.read(length).decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise ApiError(400, "Request body is not valid JSON.")
        if not isinstance(body, dict):
            raise ApiError(400, "Request body must be a JSON object.")
        return body

    def _dispatch(self, method):
        path = urlsplit(self.path).path
        if method == "GET" and path in ("/", "/index.html"):
            try:
                return self._send(200, INDEX_PATH.read_bytes(), "text/html; charset=utf-8")
            except FileNotFoundError:
                return self._json(500, {"error": "index.html must sit next to app.py."})
        if path == "/favicon.ico":
            return self._send(204, b"", "image/x-icon")
        if not path.startswith("/api/"):
            return self._json(404, {"error": "Not found."})
        try:
            for m, rx, fn in ROUTES:
                match = rx.match(path)
                if match and m == method:
                    body = self._read_body() if method in ("POST", "PUT") else {}
                    ids = {k: int(v) for k, v in match.groupdict().items()}
                    with db() as conn:
                        status, payload = fn(conn, body, **ids)
                    return self._json(status, payload)
            raise ApiError(404, "Unknown endpoint.")
        except ApiError as err:
            return self._json(err.status, {"error": err.message})
        except sqlite3.IntegrityError:
            return self._json(409, {"error": "That name already exists here."})
        except Exception as err:  # pragma: no cover
            sys.stderr.write(f"Unhandled error: {err!r}\n")
            return self._json(500, {"error": "Something went wrong on the server."})

    def do_GET(self):
        self._dispatch("GET")

    def do_POST(self):
        self._dispatch("POST")

    def do_PUT(self):
        self._dispatch("PUT")

    def do_DELETE(self):
        self._dispatch("DELETE")

    def log_message(self, fmt, *args):
        if "/api/" not in self.path:
            sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % args))


def main():
    init_db()
    port = int(sys.argv[1]) if len(sys.argv) > 1 else int(os.environ.get("PORT", 8000))
    server = ThreadingHTTPServer((HOST, port), Handler)
    print(f"Calisthenics tracker running at http://{HOST}:{port}  (data: {DB_PATH})")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
