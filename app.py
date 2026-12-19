import csv
import io
import json
import os
import sqlite3
from datetime import datetime, timedelta
from flask import Flask, jsonify, request, send_file, send_from_directory

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(BASE_DIR, "calisthenics.db")

app = Flask(__name__, static_folder=os.path.join(BASE_DIR, "static"), static_url_path="")


def get_db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    return conn


def init_db():
    conn = get_db()
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS skills (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            category TEXT NOT NULL CHECK(category IN ('Push','Pull','Balance','Legs','Core')),
            status TEXT NOT NULL DEFAULT 'Training' CHECK(status IN ('Mastered','Training','Future Goal')),
            priority TEXT NOT NULL DEFAULT 'Secondary' CHECK(priority IN ('Core Focus','Maintenance','Secondary')),
            metric_type TEXT NOT NULL DEFAULT 'reps' CHECK(metric_type IN ('reps','seconds','weighted')),
            current_pr REAL NOT NULL DEFAULT 0,
            target_value REAL,
            notes TEXT DEFAULT '',
            reference_links TEXT DEFAULT '',
            started_at TEXT,
            mastered_at TEXT,
            last_trained_at TEXT
        );

        CREATE TABLE IF NOT EXISTS progressions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            skill_id INTEGER NOT NULL,
            stage_order INTEGER NOT NULL,
            title TEXT NOT NULL,
            is_completed INTEGER NOT NULL DEFAULT 0,
            FOREIGN KEY (skill_id) REFERENCES skills(id) ON DELETE CASCADE
        );

        CREATE TABLE IF NOT EXISTS exercises (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL UNIQUE,
            metric_type TEXT NOT NULL DEFAULT 'reps' CHECK(metric_type IN ('reps','seconds','weighted')),
            notes TEXT DEFAULT ''
        );

        CREATE TABLE IF NOT EXISTS skill_exercises (
            skill_id INTEGER NOT NULL,
            exercise_id INTEGER NOT NULL,
            PRIMARY KEY (skill_id, exercise_id),
            FOREIGN KEY (skill_id) REFERENCES skills(id) ON DELETE CASCADE,
            FOREIGN KEY (exercise_id) REFERENCES exercises(id) ON DELETE CASCADE
        );

        CREATE TABLE IF NOT EXISTS constraints (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            title TEXT NOT NULL,
            severity TEXT NOT NULL DEFAULT 'Caution' CHECK(severity IN ('Info','Caution','High')),
            notes TEXT DEFAULT '',
            modifications TEXT DEFAULT ''
        );

        CREATE TABLE IF NOT EXISTS constraint_links (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            constraint_id INTEGER NOT NULL,
            skill_id INTEGER,
            category TEXT CHECK(category IS NULL OR category IN ('Push','Pull','Balance','Legs','Core')),
            FOREIGN KEY (constraint_id) REFERENCES constraints(id) ON DELETE CASCADE,
            FOREIGN KEY (skill_id) REFERENCES skills(id) ON DELETE CASCADE
        );

        CREATE TABLE IF NOT EXISTS workout_logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            log_date TEXT NOT NULL,
            skill_id INTEGER,
            exercise_id INTEGER,
            sets INTEGER NOT NULL DEFAULT 1,
            value REAL NOT NULL,
            added_weight REAL NOT NULL DEFAULT 0,
            rpe REAL,
            is_pr INTEGER NOT NULL DEFAULT 0,
            notes TEXT DEFAULT '',
            created_at TEXT NOT NULL DEFAULT (datetime('now')),
            FOREIGN KEY (skill_id) REFERENCES skills(id) ON DELETE SET NULL,
            FOREIGN KEY (exercise_id) REFERENCES exercises(id) ON DELETE SET NULL
        );
        """
    )
    conn.commit()
    conn.close()


def calculate_skill_progress(status, current_pr, target_value, completed_stages, total_stages):
    """
    Strictly backend-computed progress percentage (0..100).
    Combines progression stage ratio and PR-vs-target ratio when both exist.
    """
    if status == "Mastered":
        return 100

    stage_ratio = (completed_stages / total_stages) if total_stages > 0 else None
    pr_ratio = None
    if target_value is not None and target_value > 0:
        pr_ratio = min(max(current_pr / target_value, 0.0), 1.0)

    if stage_ratio is not None and pr_ratio is not None:
        return round(((stage_ratio * 0.6) + (pr_ratio * 0.4)) * 100)
    if stage_ratio is not None:
        return round(stage_ratio * 100)
    if pr_ratio is not None:
        return round(pr_ratio * 100)
    return 0


def compute_effective_score(metric_type, value, added_weight):
    """Metric used for PR comparison."""
    val = float(value or 0)
    wt = float(added_weight or 0)
    if metric_type == "weighted":
        return wt if wt > 0 else val
    return val


def fetch_skill_warnings(conn, skill_id, category):
    rows = conn.execute(
        """
        SELECT DISTINCT c.id, c.title, c.severity, c.notes, c.modifications
        FROM constraints c
        JOIN constraint_links cl ON cl.constraint_id = c.id
        WHERE cl.skill_id = ? OR cl.category = ?
        ORDER BY CASE c.severity WHEN 'High' THEN 1 WHEN 'Caution' THEN 2 ELSE 3 END, c.title
        """,
        (skill_id, category),
    ).fetchall()
    return [dict(r) for r in rows]


def serialize_skill(conn, row):
    s = dict(row)
    progs = conn.execute(
        "SELECT * FROM progressions WHERE skill_id = ? ORDER BY stage_order ASC, id ASC",
        (s["id"],),
    ).fetchall()
    s["progressions"] = [dict(p) for p in progs]
    completed = sum(1 for p in s["progressions"] if p["is_completed"])
    total = len(s["progressions"])
    s["progress_pct"] = calculate_skill_progress(
        s["status"], s["current_pr"], s["target_value"], completed, total
    )
    exs = conn.execute(
        """
        SELECT e.* FROM exercises e
        JOIN skill_exercises se ON se.exercise_id = e.id
        WHERE se.skill_id = ?
        ORDER BY e.name
        """,
        (s["id"],),
    ).fetchall()
    s["exercises"] = [dict(e) for e in exs]
    s["warnings"] = fetch_skill_warnings(conn, s["id"], s["category"])
    return s


@app.route("/")
def serve_index():
    return send_from_directory(app.static_folder, "index.html")


@app.route("/api/dashboard", methods=["GET"])
def api_dashboard():
    conn = get_db()
    skill_rows = conn.execute(
        "SELECT * FROM skills ORDER BY CASE priority WHEN 'Core Focus' THEN 1 WHEN 'Maintenance' THEN 2 ELSE 3 END, name"
    ).fetchall()
    skills = [serialize_skill(conn, r) for r in skill_rows]
    core_skills = [s for s in skills if s["priority"] == "Core Focus" and s["status"] != "Future Goal"]
    active_constraints = [dict(r) for r in conn.execute("SELECT * FROM constraints ORDER BY severity DESC, id DESC").fetchall()]

    # Weekly session frequency (last 8 weeks)
    today = datetime.now().date()
    week_counts = []
    for i in range(7, -1, -1):
        start = today - timedelta(days=today.weekday() + (i * 7))
        end = start + timedelta(days=6)
        cnt = conn.execute(
            "SELECT COUNT(DISTINCT log_date || '-' || COALESCE(skill_id,0) || '-' || id) FROM workout_logs WHERE log_date BETWEEN ? AND ?",
            (start.isoformat(), end.isoformat()),
        ).fetchone()[0]
        week_counts.append({"label": start.strftime("%b %d"), "count": cnt})

    # Recent logs
    recent_logs = [
        dict(r)
        for r in conn.execute(
            """
            SELECT wl.*, s.name AS skill_name, e.name AS exercise_name
            FROM workout_logs wl
            LEFT JOIN skills s ON s.id = wl.skill_id
            LEFT JOIN exercises e ON e.id = wl.exercise_id
            ORDER BY wl.log_date DESC, wl.id DESC
            LIMIT 10
            """
        ).fetchall()
    ]

    conn.close()
    return jsonify(
        {
            "stats": {
                "total_skills": len(skills),
                "mastered": sum(1 for s in skills if s["status"] == "Mastered"),
                "training": sum(1 for s in skills if s["status"] == "Training"),
                "constraints_count": len(active_constraints),
            },
            "core_skills": core_skills,
            "skills": skills,
            "weekly_frequency": week_counts,
            "recent_logs": recent_logs,
        }
    )


# ---------- SKILLS ----------
@app.route("/api/skills", methods=["GET", "POST"])
def api_skills():
    conn = get_db()
    if request.method == "GET":
        rows = conn.execute("SELECT * FROM skills ORDER BY name").fetchall()
        data = [serialize_skill(conn, r) for r in rows]
        conn.close()
        return jsonify(data)

    d = request.get_json(force=True)
    cur = conn.execute(
        """
        INSERT INTO skills (name, category, status, priority, metric_type, current_pr, target_value, notes, reference_links, started_at, mastered_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            d["name"].strip(),
            d.get("category", "Push"),
            d.get("status", "Training"),
            d.get("priority", "Secondary"),
            d.get("metric_type", "reps"),
            float(d.get("current_pr") or 0),
            float(d["target_value"]) if d.get("target_value") not in (None, "") else None,
            d.get("notes", ""),
            d.get("reference_links", ""),
            d.get("started_at") or datetime.now().date().isoformat(),
            d.get("mastered_at") or (datetime.now().date().isoformat() if d.get("status") == "Mastered" else None),
        ),
    )
    skill_id = cur.lastrowid
    for idx, title in enumerate(d.get("progressions", []), start=1):
        if title.strip():
            conn.execute(
                "INSERT INTO progressions (skill_id, stage_order, title, is_completed) VALUES (?, ?, ?, 0)",
                (skill_id, idx, title.strip()),
            )
    conn.commit()
    row = conn.execute("SELECT * FROM skills WHERE id = ?", (skill_id,)).fetchone()
    res = serialize_skill(conn, row)
    conn.close()
    return jsonify(res), 201


@app.route("/api/skills/<int:skill_id>", methods=["PUT", "DELETE"])
def api_skill_detail(skill_id):
    conn = get_db()
    if request.method == "DELETE":
        conn.execute("DELETE FROM skills WHERE id = ?", (skill_id,))
        conn.commit()
        conn.close()
        return jsonify({"deleted": True})

    d = request.get_json(force=True)
    conn.execute(
        """
        UPDATE skills SET
            name = ?, category = ?, status = ?, priority = ?, metric_type = ?,
            target_value = ?, notes = ?, reference_links = ?, started_at = ?, mastered_at = ?
        WHERE id = ?
        """,
        (
            d["name"].strip(),
            d["category"],
            d["status"],
            d["priority"],
            d.get("metric_type", "reps"),
            float(d["target_value"]) if d.get("target_value") not in (None, "") else None,
            d.get("notes", ""),
            d.get("reference_links", ""),
            d.get("started_at"),
            d.get("mastered_at") or (datetime.now().date().isoformat() if d["status"] == "Mastered" else None),
            skill_id,
        ),
    )
    conn.commit()
    row = conn.execute("SELECT * FROM skills WHERE id = ?", (skill_id,)).fetchone()
    res = serialize_skill(conn, row) if row else None
    conn.close()
    return jsonify(res)


@app.route("/api/skills/<int:skill_id>/progressions", methods=["POST"])
def api_add_progression(skill_id):
    conn = get_db()
    d = request.get_json(force=True)
    max_ord = conn.execute("SELECT COALESCE(MAX(stage_order), 0) FROM progressions WHERE skill_id = ?", (skill_id,)).fetchone()[0]
    conn.execute(
        "INSERT INTO progressions (skill_id, stage_order, title, is_completed) VALUES (?, ?, ?, 0)",
        (skill_id, max_ord + 1, d["title"].strip()),
    )
    conn.commit()
    row = conn.execute("SELECT * FROM skills WHERE id = ?", (skill_id,)).fetchone()
    res = serialize_skill(conn, row)
    conn.close()
    return jsonify(res), 201


@app.route("/api/progressions/<int:prog_id>/toggle", methods=["POST"])
def api_toggle_progression(prog_id):
    conn = get_db()
    prog = conn.execute("SELECT * FROM progressions WHERE id = ?", (prog_id,)).fetchone()
    if not prog:
        conn.close()
        return jsonify({"error": "Not found"}), 404
    new_val = 0 if prog["is_completed"] else 1
    conn.execute("UPDATE progressions SET is_completed = ? WHERE id = ?", (new_val, prog_id))
    conn.commit()
    row = conn.execute("SELECT * FROM skills WHERE id = ?", (prog["skill_id"],)).fetchone()
    res = serialize_skill(conn, row)
    conn.close()
    return jsonify(res)


@app.route("/api/progressions/<int:prog_id>", methods=["DELETE"])
def api_delete_progression(prog_id):
    conn = get_db()
    conn.execute("DELETE FROM progressions WHERE id = ?", (prog_id,))
    conn.commit()
    conn.close()
    return jsonify({"deleted": True})


@app.route("/api/skills/<int:skill_id>/trend", methods=["GET"])
def api_skill_trend(skill_id):
    conn = get_db()
    rows = conn.execute(
        """
        SELECT log_date, value, added_weight, is_pr
        FROM workout_logs
        WHERE skill_id = ?
        ORDER BY log_date ASC, id ASC
        """,
        (skill_id,),
    ).fetchall()
    conn.close()
    return jsonify([dict(r) for r in rows])


# ---------- EXERCISES ----------
@app.route("/api/exercises", methods=["GET", "POST"])
def api_exercises():
    conn = get_db()
    if request.method == "GET":
        rows = conn.execute("SELECT * FROM exercises ORDER BY name").fetchall()
        data = []
        for r in rows:
            ex = dict(r)
            links = conn.execute(
                "SELECT s.id, s.name FROM skills s JOIN skill_exercises se ON se.skill_id = s.id WHERE se.exercise_id = ?",
                (ex["id"],),
            ).fetchall()
            ex["linked_skills"] = [dict(l) for l in links]
            data.append(ex)
        conn.close()
        return jsonify(data)

    d = request.get_json(force=True)
    cur = conn.execute(
        "INSERT INTO exercises (name, metric_type, notes) VALUES (?, ?, ?)",
        (d["name"].strip(), d.get("metric_type", "reps"), d.get("notes", "")),
    )
    ex_id = cur.lastrowid
    for sid in d.get("skill_ids", []):
        conn.execute("INSERT OR IGNORE INTO skill_exercises (skill_id, exercise_id) VALUES (?, ?)", (int(sid), ex_id))
    conn.commit()
    conn.close()
    return jsonify({"id": ex_id}), 201


@app.route("/api/exercises/<int:ex_id>", methods=["DELETE"])
def api_delete_exercise(ex_id):
    conn = get_db()
    conn.execute("DELETE FROM exercises WHERE id = ?", (ex_id,))
    conn.commit()
    conn.close()
    return jsonify({"deleted": True})


@app.route("/api/exercises/<int:ex_id>/link", methods=["POST"])
def api_link_exercise(ex_id):
    conn = get_db()
    d = request.get_json(force=True)
    conn.execute("DELETE FROM skill_exercises WHERE exercise_id = ?", (ex_id,))
    for sid in d.get("skill_ids", []):
        conn.execute("INSERT OR IGNORE INTO skill_exercises (skill_id, exercise_id) VALUES (?, ?)", (int(sid), ex_id))
    conn.commit()
    conn.close()
    return jsonify({"linked": True})


# ---------- CONSTRAINTS ----------
@app.route("/api/constraints", methods=["GET", "POST"])
def api_constraints():
    conn = get_db()
    if request.method == "GET":
        rows = conn.execute("SELECT * FROM constraints ORDER BY CASE severity WHEN 'High' THEN 1 WHEN 'Caution' THEN 2 ELSE 3 END, id DESC").fetchall()
        data = []
        for r in rows:
            c = dict(r)
            links = conn.execute(
                """
                SELECT cl.id, cl.skill_id, cl.category, s.name AS skill_name
                FROM constraint_links cl
                LEFT JOIN skills s ON s.id = cl.skill_id
                WHERE cl.constraint_id = ?
                """,
                (c["id"],),
            ).fetchall()
            c["links"] = [dict(l) for l in links]
            data.append(c)
        conn.close()
        return jsonify(data)

    d = request.get_json(force=True)
    cur = conn.execute(
        "INSERT INTO constraints (title, severity, notes, modifications) VALUES (?, ?, ?, ?)",
        (d["title"].strip(), d.get("severity", "Caution"), d.get("notes", ""), d.get("modifications", "")),
    )
    cid = cur.lastrowid
    for sid in d.get("skill_ids", []):
        conn.execute("INSERT INTO constraint_links (constraint_id, skill_id) VALUES (?, ?)", (cid, int(sid)))
    for cat in d.get("categories", []):
        if cat:
            conn.execute("INSERT INTO constraint_links (constraint_id, category) VALUES (?, ?)", (cid, cat))
    conn.commit()
    conn.close()
    return jsonify({"id": cid}), 201


@app.route("/api/constraints/<int:cid>", methods=["DELETE"])
def api_delete_constraint(cid):
    conn = get_db()
    conn.execute("DELETE FROM constraints WHERE id = ?", (cid,))
    conn.commit()
    conn.close()
    return jsonify({"deleted": True})


# ---------- WORKOUT LOGS (PR Detection + Auto-Update) ----------
@app.route("/api/logs", methods=["GET", "POST"])
def api_logs():
    conn = get_db()
    if request.method == "GET":
        rows = conn.execute(
            """
            SELECT wl.*, s.name AS skill_name, e.name AS exercise_name
            FROM workout_logs wl
            LEFT JOIN skills s ON s.id = wl.skill_id
            LEFT JOIN exercises e ON e.id = wl.exercise_id
            ORDER BY wl.log_date DESC, wl.id DESC
            """
        ).fetchall()
        conn.close()
        return jsonify([dict(r) for r in rows])

    d = request.get_json(force=True)
    log_date = d.get("log_date") or datetime.now().date().isoformat()
    skill_id = int(d["skill_id"]) if d.get("skill_id") not in (None, "") else None
    exercise_id = int(d["exercise_id"]) if d.get("exercise_id") not in (None, "") else None
    sets = int(d.get("sets") or 1)
    value = float(d["value"])
    added_weight = float(d.get("added_weight") or 0)
    rpe = float(d["rpe"]) if d.get("rpe") not in (None, "") else None
    notes = d.get("notes", "")

    is_pr = 0
    new_progress = None
    if skill_id:
        skill = conn.execute("SELECT * FROM skills WHERE id = ?", (skill_id,)).fetchone()
        if skill:
            score = compute_effective_score(skill["metric_type"], value, added_weight)
            if score > float(skill["current_pr"] or 0):
                is_pr = 1
                conn.execute(
                    "UPDATE skills SET current_pr = ?, last_trained_at = ? WHERE id = ?",
                    (score, log_date, skill_id),
                )
            else:
                conn.execute("UPDATE skills SET last_trained_at = ? WHERE id = ?", (log_date, skill_id))

    cur = conn.execute(
        """
        INSERT INTO workout_logs (log_date, skill_id, exercise_id, sets, value, added_weight, rpe, is_pr, notes)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (log_date, skill_id, exercise_id, sets, value, added_weight, rpe, is_pr, notes),
    )
    conn.commit()
    if skill_id:
        updated_skill = conn.execute("SELECT * FROM skills WHERE id = ?", (skill_id,)).fetchone()
        if updated_skill:
            new_progress = serialize_skill(conn, updated_skill)["progress_pct"]
    conn.close()
    return jsonify({"id": cur.lastrowid, "is_pr": bool(is_pr), "progress_pct": new_progress}), 201


@app.route("/api/logs/<int:log_id>", methods=["DELETE"])
def api_delete_log(log_id):
    conn = get_db()
    conn.execute("DELETE FROM workout_logs WHERE id = ?", (log_id,))
    conn.commit()
    conn.close()
    return jsonify({"deleted": True})


# ---------- BACKUP & RESTORE ----------
TABLES = ["skills", "progressions", "exercises", "skill_exercises", "constraints", "constraint_links", "workout_logs"]


@app.route("/api/backup/export/json", methods=["GET"])
def export_json():
    conn = get_db()
    payload = {"exported_at": datetime.now().isoformat(), "version": 1, "tables": {}}
    for t in TABLES:
        rows = conn.execute(f"SELECT * FROM {t}").fetchall()
        payload["tables"][t] = [dict(r) for r in rows]
    conn.close()
    buf = io.BytesIO(json.dumps(payload, indent=2).encode("utf-8"))
    buf.seek(0)
    return send_file(buf, mimetype="application/json", as_attachment=True, download_name="calisthenics_backup.json")


@app.route("/api/backup/import/json", methods=["POST"])
def import_json():
    payload = request.get_json(force=True)
    tables = payload.get("tables", {})
    conn = get_db()
    conn.execute("PRAGMA foreign_keys = OFF;")
    try:
        for t in reversed(TABLES):
            conn.execute(f"DELETE FROM {t}")
        for t in TABLES:
            for row in tables.get(t, []):
                cols = list(row.keys())
                placeholders = ",".join(["?"] * len(cols))
                col_names = ",".join(cols)
                conn.execute(f"INSERT INTO {t} ({col_names}) VALUES ({placeholders})", [row[c] for c in cols])
        conn.commit()
    finally:
        conn.execute("PRAGMA foreign_keys = ON;")
        conn.close()
    return jsonify({"imported": True})


@app.route("/api/backup/export/csv/<string:kind>", methods=["GET"])
def export_csv(kind):
    conn = get_db()
    out = io.StringIO()
    writer = csv.writer(out)
    if kind == "skills":
        rows = conn.execute("SELECT * FROM skills ORDER BY id").fetchall()
        if rows:
            writer.writerow(rows[0].keys())
            for r in rows:
                writer.writerow(list(r))
        filename = "skills.csv"
    else:
        rows = conn.execute("SELECT * FROM workout_logs ORDER BY log_date DESC, id DESC").fetchall()
        if rows:
            writer.writerow(rows[0].keys())
            for r in rows:
                writer.writerow(list(r))
        filename = "workout_logs.csv"
    conn.close()
    buf = io.BytesIO(out.getvalue().encode("utf-8"))
    buf.seek(0)
    return send_file(buf, mimetype="text/csv", as_attachment=True, download_name=filename)


@app.route("/api/backup/export/db", methods=["GET"])
def export_db():
    return send_file(DB_PATH, as_attachment=True, download_name="calisthenics_snapshot.db")


# ---------- SEED & CLEAR ----------
@app.route("/api/seed", methods=["POST"])
def api_seed():
    conn = get_db()
    # Check if already seeded
    if conn.execute("SELECT COUNT(*) FROM skills").fetchone()[0] > 0:
        conn.close()
        return jsonify({"message": "Database already has data."}), 400

    today = datetime.now().date()
    # Skills
    hspu_id = conn.execute(
        """
        INSERT INTO skills (name, category, status, priority, metric_type, current_pr, target_value, notes, started_at, last_trained_at)
        VALUES ('Handstand Push-up', 'Push', 'Training', 'Core Focus', 'reps', 3, 8, 'Focus on strict elbow tuck and controlled negatives.', ?, ?)
        """,
        ((today - timedelta(days=30)).isoformat(), today.isoformat()),
    ).lastrowid
    for idx, (title, done) in enumerate(
        [
            ("Wall Handstand Hold (30s)", 1),
            ("Elevated Pike Push-ups", 1),
            ("Strict Handstand Negatives", 1),
            ("Wall HSPU", 0),
            ("Freestanding HSPU", 0),
        ],
        start=1,
    ):
        conn.execute(
            "INSERT INTO progressions (skill_id, stage_order, title, is_completed) VALUES (?, ?, ?, ?)",
            (hspu_id, idx, title, done),
        )

    hs_id = conn.execute(
        """
        INSERT INTO skills (name, category, status, priority, metric_type, current_pr, target_value, notes, started_at, mastered_at, last_trained_at)
        VALUES ('Freestanding Handstand', 'Balance', 'Mastered', 'Maintenance', 'seconds', 45, 30, 'Maintain clean line with active finger balancing.', ?, ?, ?)
        """,
        ((today - timedelta(days=90)).isoformat(), (today - timedelta(days=10)).isoformat(), (today - timedelta(days=2)).isoformat()),
    ).lastrowid
    conn.execute("INSERT INTO progressions (skill_id, stage_order, title, is_completed) VALUES (?, 1, 'Chest-to-Wall Hold', 1)", (hs_id,))
    conn.execute("INSERT INTO progressions (skill_id, stage_order, title, is_completed) VALUES (?, 2, 'Freestanding 30s Hold', 1)", (hs_id,))

    # Exercises
    e1 = conn.execute("INSERT INTO exercises (name, metric_type, notes) VALUES ('Pike Push-up', 'reps', 'Elevating feet increases shoulder load.')").lastrowid
    e2 = conn.execute("INSERT INTO exercises (name, metric_type, notes) VALUES ('Handstand Negative', 'reps', 'Lower over 4-5 seconds.')").lastrowid
    conn.execute("INSERT INTO skill_exercises VALUES (?, ?)", (hspu_id, e1))
    conn.execute("INSERT INTO skill_exercises VALUES (?, ?)", (hspu_id, e2))

    # Constraint warning
    cid = conn.execute(
        """
        INSERT INTO constraints (title, severity, notes, modifications)
        VALUES ('Shoulder Blade Asymmetry & Past Partial Tear', 'Caution', 'Mild winged scapula and residual discomfort under deep overhead fatigue.', 'Prioritize scapular push-ups warm-up, cap volume at RPE 8, stop immediately on sharp pain.')
        """
    ).lastrowid
    conn.execute("INSERT INTO constraint_links (constraint_id, skill_id) VALUES (?, ?)", (cid, hspu_id))
    conn.execute("INSERT INTO constraint_links (constraint_id, category) VALUES (?, 'Push')", (cid,))

    # Sample logs for trend chart
    for days_ago, val, pr in [(21, 1, 1), (14, 2, 1), (7, 2, 0), (2, 3, 1)]:
        conn.execute(
            "INSERT INTO workout_logs (log_date, skill_id, exercise_id, sets, value, added_weight, rpe, is_pr, notes) VALUES (?, ?, ?, 3, ?, 0, 8, ?, 'Sample session')",
            ((today - timedelta(days=days_ago)).isoformat(), hspu_id, e2, val, pr),
        )

    conn.commit()
    conn.close()
    return jsonify({"seeded": True}), 201


@app.route("/api/clear", methods=["POST"])
def api_clear():
    conn = get_db()
    conn.execute("PRAGMA foreign_keys = OFF;")
    for t in reversed(TABLES):
        conn.execute(f"DELETE FROM {t}")
    conn.execute("PRAGMA foreign_keys = ON;")
    conn.commit()
    conn.close()
    return jsonify({"cleared": True})


init_db()

if __name__ == "__main__":
    app.run(host="127.0.0.1", port=5000, debug=True)
