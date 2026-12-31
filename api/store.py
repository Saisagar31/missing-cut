"""SQLite state. Every write is one BEGIN IMMEDIATE transaction."""
import hashlib
import json
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone

from api import config, engine
from api.errors import ApiError

SCHEMA_VERSION = 1
RUBRIC_VERSION = "clarity-stability-framing-1"
STILLS_MS = (500, 2000, 3500)
EMPTY_REVIEW = {"proposal": None, "confirmed_tags": [], "basis": "", "organiser_note": "", "status": "pending"}
CLIP_COLUMNS = {"status", "reason", "media_version", "first_frame", "frame_count", "source_order", "note",
                "confirmed_title", "right_local", "right_external", "right_public"}

SCHEMA = """
CREATE TABLE IF NOT EXISTS project (
  id TEXT PRIMARY KEY, name TEXT NOT NULL, priorities TEXT NOT NULL, created_at TEXT NOT NULL,
  state_version INTEGER NOT NULL DEFAULT 1, head_id TEXT, approved_revision_id TEXT,
  FOREIGN KEY (id, head_id) REFERENCES revision (project_id, id),
  FOREIGN KEY (id, approved_revision_id) REFERENCES revision (project_id, id));
CREATE TABLE IF NOT EXISTS clip (
  project_id TEXT NOT NULL REFERENCES project (id), id TEXT NOT NULL,
  title TEXT NOT NULL, confirmed_title TEXT, source_order INTEGER NOT NULL CHECK (source_order > 0),
  media_version TEXT NOT NULL DEFAULT '', media_kind TEXT NOT NULL CHECK (media_kind IN ('illustration', 'recording')),
  first_frame INTEGER NOT NULL, frame_count INTEGER NOT NULL DEFAULT 0,
  status TEXT NOT NULL DEFAULT 'processing' CHECK (status IN ('processing', 'ready', 'failed', 'withdrawn')),
  reason TEXT, note TEXT NOT NULL DEFAULT '',
  right_local INTEGER NOT NULL DEFAULT 1, right_external INTEGER NOT NULL DEFAULT 0,
  right_public INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (project_id, id));
CREATE TABLE IF NOT EXISTS tag_review (
  seq INTEGER PRIMARY KEY AUTOINCREMENT, project_id TEXT NOT NULL, clip_id TEXT NOT NULL,
  at TEXT NOT NULL, review TEXT NOT NULL,
  FOREIGN KEY (project_id, clip_id) REFERENCES clip (project_id, id));
CREATE INDEX IF NOT EXISTS tag_review_clip ON tag_review (project_id, clip_id, seq);
CREATE TABLE IF NOT EXISTS rating (
  project_id TEXT NOT NULL, clip_id TEXT NOT NULL, rubric_version TEXT NOT NULL,
  clarity INTEGER NOT NULL CHECK (clarity BETWEEN 1 AND 5),
  stability INTEGER NOT NULL CHECK (stability BETWEEN 1 AND 5),
  framing INTEGER NOT NULL CHECK (framing BETWEEN 1 AND 5),
  PRIMARY KEY (project_id, clip_id),
  FOREIGN KEY (project_id, clip_id) REFERENCES clip (project_id, id));
CREATE TABLE IF NOT EXISTS revision (
  project_id TEXT NOT NULL REFERENCES project (id), id TEXT NOT NULL, seq INTEGER NOT NULL,
  parent_id TEXT, clip_ids TEXT NOT NULL, locks TEXT NOT NULL, action TEXT NOT NULL,
  state_at_save INTEGER NOT NULL, media_versions TEXT NOT NULL,
  PRIMARY KEY (project_id, id), UNIQUE (project_id, seq),
  FOREIGN KEY (project_id, parent_id) REFERENCES revision (project_id, id));
CREATE TABLE IF NOT EXISTS undo_target (
  seq INTEGER PRIMARY KEY AUTOINCREMENT, project_id TEXT NOT NULL, revision_id TEXT NOT NULL,
  FOREIGN KEY (project_id, revision_id) REFERENCES revision (project_id, id));
CREATE TABLE IF NOT EXISTS job (
  id TEXT PRIMARY KEY, project_id TEXT NOT NULL REFERENCES project (id),
  type TEXT NOT NULL CHECK (type IN ('media', 'analysis', 'edl', 'mp4')), clip_id TEXT, revision_id TEXT,
  status TEXT NOT NULL DEFAULT 'queued' CHECK (status IN ('queued', 'running', 'done', 'failed', 'cancelled')),
  error_code TEXT, message TEXT NOT NULL DEFAULT '', payload TEXT NOT NULL,
  FOREIGN KEY (project_id, clip_id) REFERENCES clip (project_id, id),
  FOREIGN KEY (project_id, revision_id) REFERENCES revision (project_id, id));
CREATE TABLE IF NOT EXISTS permission_audit (
  seq INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT NOT NULL,
  project_id TEXT NOT NULL REFERENCES project (id), clip_id TEXT, event TEXT NOT NULL, detail TEXT NOT NULL);
-- scope is '' for creations (global) and the project ID for everything else.
CREATE TABLE IF NOT EXISTS idempotency (
  scope TEXT NOT NULL, request_id TEXT NOT NULL, project_id TEXT NOT NULL REFERENCES project (id),
  fingerprint TEXT NOT NULL, status INTEGER NOT NULL, response TEXT,
  PRIMARY KEY (scope, request_id));
"""


# --- connections -----------------------------------------------------------

def _open() -> sqlite3.Connection:
    conn = sqlite3.connect(config.db_path(), timeout=30, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA secure_delete=ON")  # withdrawn text is overwritten, not just unlinked
    return conn


def init() -> None:
    config.runtime().mkdir(parents=True, exist_ok=True)
    conn = _open()
    try:
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        if version > SCHEMA_VERSION:
            raise RuntimeError("This database was made by a newer version of the app.")
        conn.execute("PRAGMA journal_mode=WAL")
        conn.executescript(f"BEGIN IMMEDIATE;{SCHEMA}PRAGMA user_version={SCHEMA_VERSION};COMMIT;")
    finally:
        conn.close()
    scrub()


def scrub() -> None:
    """Empty the write-ahead log, which still holds withdrawn text after the commit. If a reader is busy, init() retries."""
    conn = _open()
    try:
        conn.execute("PRAGMA busy_timeout=2000")
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
    except sqlite3.OperationalError:
        pass  # locked: same as busy
    finally:
        conn.close()


@contextmanager
def connect():
    """A consistent read snapshot. Writes fail here: use mutate or system_change."""
    conn = _open()
    try:
        conn.execute("PRAGMA query_only=ON")
        conn.execute("BEGIN")
        yield conn
    finally:
        conn.close()


@contextmanager
def _write():
    conn = _open()
    try:
        conn.execute("BEGIN IMMEDIATE")
        yield conn
        conn.execute("COMMIT")
    finally:
        conn.close()  # an open transaction rolls back


# --- transactions ----------------------------------------------------------

def _digest(fingerprint: dict) -> str:
    return hashlib.sha256(json.dumps(fingerprint, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _replay(conn, scope: str, request_id: str, digest: str) -> tuple[int, dict] | None:
    row = conn.execute("SELECT * FROM idempotency WHERE scope=? AND request_id=?", (scope, request_id)).fetchone()
    if row is None:
        return None
    if row["fingerprint"] != digest:
        raise ApiError("request_id_reused", "This request ID was already used for a different change. Use a new one.")
    # Project replies are rebuilt from current state, so a retry can never bring back withdrawn content.
    return row["status"], json.loads(row["response"]) if row["response"] else load_project(conn, row["project_id"])


def _remember(conn, scope, request_id, project_id, digest, status, body) -> None:
    conn.execute("INSERT INTO idempotency VALUES (?,?,?,?,?,?)",
                 (scope, request_id, project_id, digest, status, None if body is None else json.dumps(body)))


def _project_row(conn, project_id: str) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM project WHERE id=?", (project_id,)).fetchone()
    if row is None:
        raise ApiError("not_found", "This project was not found. Go back to the project list.")
    return row


def mutate(project_id: str, request_id: str, base_version: int, fingerprint: dict, fn, status: int = 200):
    """fn(conn) -> (body | None, bump). None means the full Project after the bump. Any exception undoes everything."""
    digest = _digest(fingerprint)
    with _write() as conn:
        version = _project_row(conn, project_id)["state_version"]
        replay = _replay(conn, project_id, request_id, digest)
        if replay:
            return replay
        if version != base_version:
            raise ApiError("stale_version", "This cut changed. Refresh to compare again.", version)
        body, bump = fn(conn)
        if bump:
            _bump(conn, project_id)
        _remember(conn, project_id, request_id, project_id, digest, status, body)
        return status, load_project(conn, project_id) if body is None else body


def system_change(project_id: str, fn, bump: bool = True) -> None:
    """For finished jobs: same transaction rules, no request ID."""
    with _write() as conn:
        _project_row(conn, project_id)
        fn(conn)
        if bump:
            _bump(conn, project_id)


def _bump(conn, project_id: str) -> None:
    conn.execute("UPDATE project SET state_version=state_version+1 WHERE id=?", (project_id,))


def create_project(request_id: str, fingerprint: dict, name: str, priorities: list[str], fill=None):
    """fill(conn, project_id) adds sample clips inside the same transaction."""
    digest = _digest(fingerprint)
    with _write() as conn:
        replay = _replay(conn, "", request_id, digest)
        if replay:
            return replay
        project_id = "p" + uuid.uuid4().hex[:16]
        conn.execute("INSERT INTO project (id, name, priorities, created_at) VALUES (?,?,?,?)",
                     (project_id, name, json.dumps(priorities), _now()))
        if fill:
            fill(conn, project_id)
        _remember(conn, "", request_id, project_id, digest, 201, None)
        return 201, load_project(conn, project_id)


# --- reading ---------------------------------------------------------------

def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def list_projects(conn) -> list[dict]:
    return [dict(r) for r in conn.execute("SELECT id, name, state_version FROM project ORDER BY created_at, rowid")]


def _load_clips(conn, project_id: str, clip_id: str | None = None) -> list[dict]:
    rows = conn.execute(
        """SELECT c.*, r.clarity, r.stability, r.framing,
             (SELECT review FROM tag_review t WHERE t.project_id=c.project_id AND t.clip_id=c.id
              ORDER BY seq DESC LIMIT 1) AS review
           FROM clip c LEFT JOIN rating r ON r.project_id=c.project_id AND r.clip_id=c.id
           WHERE c.project_id=:p AND (:c IS NULL OR c.id=:c) ORDER BY c.source_order, c.id""",
        {"p": project_id, "c": clip_id})
    return [_wire_clip(row) for row in rows]


def _wire_clip(row: sqlite3.Row) -> dict:
    review = json.loads(row["review"]) if row["review"] else dict(EMPTY_REVIEW)
    ratings = None if row["clarity"] is None else {k: row[k] for k in ("clarity", "stability", "framing")}
    ready = row["status"] == "ready"
    base = f"/api/projects/{row['project_id']}/clips/{row['id']}/media/{row['media_version']}/"
    confirmed = review["status"] == "confirmed"
    clip = {
        "id": row["id"], "title": (confirmed and row["confirmed_title"]) or row["title"],
        "source_order": row["source_order"], "media_version": row["media_version"], "media_kind": row["media_kind"],
        "first_frame": row["first_frame"], "frame_count": row["frame_count"], "status": row["status"],
        "reason": row["reason"],
        "rights": {k: bool(row["right_" + k]) for k in ("local", "external", "public")},
        "review": review, "ratings": ratings, "q": engine.quality(ratings), "eligible": False,
        "proxy_url": base + "proxy.mp4" if ready else None, "thumbnail_url": base + "thumb.jpg" if ready else None,
        "frames": [{"ms": ms, "url": f"{base}{ms}.jpg"} for ms in STILLS_MS] if ready else [],
        "note": row["note"]}
    why = engine.ineligible_reason(clip)
    clip["eligible"], clip["reason"] = why is None, clip["reason"] or why
    return clip


def load_clip(conn, project_id: str, clip_id: str) -> dict:
    clips = _load_clips(conn, project_id, clip_id)
    if not clips:
        raise ApiError("not_found", "This shot was not found in the project.")
    return clips[0]


def load_project(conn, project_id: str) -> dict:
    row = _project_row(conn, project_id)
    clips = _load_clips(conn, project_id)
    usable = {c["id"]: c["media_version"] for c in clips if c["eligible"]}
    revisions = {}
    for r in conn.execute("SELECT * FROM revision WHERE project_id=? ORDER BY seq", (project_id,)):
        ids, versions = json.loads(r["clip_ids"]), json.loads(r["media_versions"])
        revisions[r["id"]] = {
            "id": r["id"], "parent_id": r["parent_id"], "clip_ids": ids, "locks": json.loads(r["locks"]),
            "action": json.loads(r["action"]), "state_at_save": r["state_at_save"], "media_versions": versions,
            "blocked_ids": sorted(i for i in ids if usable.get(i) != versions[i])}
    priorities, head = json.loads(row["priorities"]), revisions.get(row["head_id"])
    coverage = engine.coverage(clips, priorities, head["clip_ids"] if head else [])
    if head and head["blocked_ids"]:
        coverage["mean_q"] = None
    target = _undo_top(conn, project_id)
    return {
        "id": row["id"], "name": row["name"], "fps": 30, "target_frames": 600, "priorities": priorities,
        "state_version": row["state_version"], "head_id": row["head_id"],
        "approved_revision_id": row["approved_revision_id"], "clips": clips, "revisions": list(revisions.values()),
        "coverage": coverage,
        "undo_target_id": target["revision_id"] if target and not revisions[target["revision_id"]]["blocked_ids"] else None}


def review_history(conn, project_id: str, clip_id: str) -> list[dict]:
    load_clip(conn, project_id, clip_id)
    return [{"at": r["at"], "review": json.loads(r["review"])} for r in conn.execute(
        "SELECT at, review FROM tag_review WHERE project_id=? AND clip_id=? ORDER BY seq", (project_id, clip_id))]


# --- clips and reviews -----------------------------------------------------

def add_clip(conn, project_id, title, source_order, media_kind, first_frame, clip_id=None) -> str:
    if clip_id is None:
        count = conn.execute("SELECT count(*) FROM clip WHERE project_id=?", (project_id,)).fetchone()[0]
        clip_id = f"U{count + 1:02d}"
    conn.execute("INSERT INTO clip (project_id, id, title, source_order, media_kind, first_frame) VALUES (?,?,?,?,?,?)",
                 (project_id, clip_id, title, source_order, media_kind, first_frame))
    audit(conn, project_id, clip_id, "rights", {"local": True, "external": False, "public": False})
    return clip_id


def update_clip(conn, project_id, clip_id, **columns) -> None:
    if not columns.keys() <= CLIP_COLUMNS:
        raise ValueError("Unknown clip column")
    _not_withdrawn(conn, project_id, clip_id)
    conn.execute(f"UPDATE clip SET {', '.join(k + '=?' for k in columns)} WHERE project_id=? AND id=?",
                 (*columns.values(), project_id, clip_id))


def _not_withdrawn(conn, project_id, clip_id) -> dict:
    """A late job or a human edit must never bring a withdrawn shot back."""
    clip = load_clip(conn, project_id, clip_id)
    if clip["status"] == "withdrawn":
        raise ApiError("rights_blocked", "This shot was withdrawn. Import it again with fresh permission to use it.")
    return clip


def add_review(conn, project_id, clip_id, **fields) -> None:
    """Append an event: the current review with these fields replaced."""
    review = _not_withdrawn(conn, project_id, clip_id)["review"] | fields
    review["confirmed_tags"] = sorted(review["confirmed_tags"])
    conn.execute("INSERT INTO tag_review (project_id, clip_id, at, review) VALUES (?,?,?,?)",
                 (project_id, clip_id, _now(), json.dumps(review)))


def add_proposal(conn, project_id, clip_id, proposal: dict) -> None:
    add_review(conn, project_id, clip_id, proposal=proposal)


def set_ratings(conn, project_id, clip_id, ratings: dict | None) -> None:
    conn.execute("DELETE FROM rating WHERE project_id=? AND clip_id=?", (project_id, clip_id))
    if ratings:
        conn.execute("INSERT INTO rating VALUES (:p, :c, :v, :clarity, :stability, :framing)",
                     {"p": project_id, "c": clip_id, "v": RUBRIC_VERSION, **ratings})


def withdraw_clip(conn, project_id, clip_id) -> list[str]:
    """Remove what was said about the shot, keep its ID so history still reads. Returns the clip's stopped job IDs."""
    conn.execute("""UPDATE clip SET status='withdrawn', reason='Permission was withdrawn.', note='',
                    title='Withdrawn clip', confirmed_title=NULL,
                    right_local=0, right_external=0, right_public=0 WHERE project_id=? AND id=?""", (project_id, clip_id))
    conn.execute("UPDATE tag_review SET review=? WHERE project_id=? AND clip_id=?",
                 (json.dumps(EMPTY_REVIEW), project_id, clip_id))
    set_ratings(conn, project_id, clip_id, None)
    return cancel_clip_jobs(conn, project_id, clip_id, ("media", "analysis"))


def audit(conn, project_id, clip_id, event, detail) -> None:
    conn.execute("INSERT INTO permission_audit (at, project_id, clip_id, event, detail) VALUES (?,?,?,?,?)",
                 (_now(), project_id, clip_id, event, json.dumps(detail)))


# --- revisions -------------------------------------------------------------

def _undo_top(conn, project_id) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM undo_target WHERE project_id=? ORDER BY seq DESC LIMIT 1",
                        (project_id,)).fetchone()


def pop_undo(conn, project_id) -> str | None:
    top = _undo_top(conn, project_id)
    if top is None:
        return None
    conn.execute("DELETE FROM undo_target WHERE seq=?", (top["seq"],))
    return top["revision_id"]


def push_undo(conn, project_id, revision_id) -> None:
    conn.execute("INSERT INTO undo_target (project_id, revision_id) VALUES (?,?)", (project_id, revision_id))


def add_revision(conn, project_id, clip_ids, locks, media_versions, type, **action) -> None:
    """Append an immutable cut and make it the head. The caller returns bump=True."""
    row = _project_row(conn, project_id)
    seq = conn.execute("SELECT count(*) FROM revision WHERE project_id=?", (project_id,)).fetchone()[0] + 1
    detail = {"type": type, "in": None, "out": None, "clip_id": None, "restored_id": None} | action
    conn.execute("INSERT INTO revision VALUES (?,?,?,?,?,?,?,?,?)",
                 (project_id, f"r{seq}", seq, row["head_id"], json.dumps(clip_ids), json.dumps(sorted(locks)),
                  json.dumps(detail), row["state_version"] + 1, json.dumps(media_versions)))
    conn.execute("UPDATE project SET head_id=? WHERE id=?", (f"r{seq}", project_id))


def invalidate(conn, project_id) -> list[str]:
    """Clear approval and stop its exports, finished ones included."""
    conn.execute("UPDATE project SET approved_revision_id=NULL WHERE id=?", (project_id,))
    return [r["id"] for r in conn.execute(
        """UPDATE job SET status='cancelled', message='The cut changed. Approve and export again.'
           WHERE project_id=? AND type IN ('edl', 'mp4') AND status IN ('queued', 'running', 'done') RETURNING id""",
        (project_id,)).fetchall()]


# --- jobs ------------------------------------------------------------------

def add_job(conn, project_id, type, clip_id=None, revision_id=None, payload: dict | None = None) -> str:
    job_id = "j" + uuid.uuid4().hex
    conn.execute("INSERT INTO job (id, project_id, type, clip_id, revision_id, payload) VALUES (?,?,?,?,?,?)",
                 (job_id, project_id, type, clip_id, revision_id, json.dumps(payload or {})))
    return job_id


def load_job(conn, project_id, job_id) -> dict:
    row = conn.execute("SELECT * FROM job WHERE id=? AND project_id=?", (job_id, project_id)).fetchone()
    if row is None:
        raise ApiError("not_found", "This job was not found in the project.")
    job = {k: row[k] for k in ("id", "project_id", "type", "clip_id", "revision_id", "status", "error_code", "message")}
    authorised = row["type"] in ("edl", "mp4") and row["status"] == "done" and _authorised(conn, row)
    return job | {"output_url": f"/api/projects/{project_id}/jobs/{job_id}/download" if authorised else None}


def _authorised(conn, job: sqlite3.Row) -> bool:
    project = load_project(conn, job["project_id"])
    if job["revision_id"] is None or project["approved_revision_id"] != job["revision_id"]:
        return False
    revision = next(r for r in project["revisions"] if r["id"] == job["revision_id"])
    public = {c["id"] for c in project["clips"] if c["rights"]["public"]}
    needs_public = json.loads(job["payload"]).get("audience") == "public"
    return not revision["blocked_ids"] and (not needs_public or public.issuperset(revision["clip_ids"]))


def job_payload(conn, job_id) -> tuple[str, dict]:
    row = conn.execute("SELECT project_id, payload FROM job WHERE id=?", (job_id,)).fetchone()
    if row is None:
        raise ApiError("not_found", "This job was not found.")
    return row["project_id"], json.loads(row["payload"])


def set_job(conn, job_id, status, message="", error_code=None) -> bool:
    """False if the job already ended, so a cancelled job can never turn into a done one."""
    return conn.execute(
        "UPDATE job SET status=?, message=?, error_code=? WHERE id=? AND status IN ('queued', 'running')",
        (status, message, error_code, job_id)).rowcount == 1


def cancel_clip_jobs(conn, project_id, clip_id, types: tuple[str, ...]) -> list[str]:
    return [r["id"] for r in conn.execute(
        f"""UPDATE job SET status='cancelled', message='Permission changed for this shot.'
            WHERE project_id=? AND clip_id=? AND type IN ({','.join('?' * len(types))})
            AND status IN ('queued', 'running') RETURNING id""", (project_id, clip_id, *types)).fetchall()]


def interrupted_jobs(conn) -> list[str]:
    return [r["id"] for r in conn.execute("SELECT id FROM job WHERE status IN ('queued', 'running') ORDER BY rowid")]
