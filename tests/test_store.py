import sqlite3

import pytest

from api import store
from api.errors import ApiError


@pytest.fixture
def project(runtime):
    store.init()
    return store.create_project("make", {"m": 1}, "Fest", ["repair"])[1]


def add(project, status="processing", **columns):
    ids = []

    def fn(conn):
        ids.append(store.add_clip(conn, project["id"], "Shot", 1, "recording", 30))
        store.update_clip(conn, project["id"], ids[0], status=status, **columns)
    store.system_change(project["id"], fn)
    return ids[0]


def load(project):
    with store.connect() as conn:
        return store.load_project(conn, project["id"])


def test_init_twice_keeps_data_and_refuses_a_newer_database(project, runtime):
    store.init()
    assert load(project) == project
    conn = sqlite3.connect(runtime / "app.sqlite3")
    assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    conn.execute("PRAGMA user_version=99")
    conn.close()
    with pytest.raises(RuntimeError):
        store.init()


def test_connect_is_read_only(project):
    with store.connect() as conn, pytest.raises(sqlite3.OperationalError):
        conn.execute("UPDATE project SET name='x'")


def test_foreign_keys_reject_orphans(project):
    def orphan(conn):
        store.add_job(conn, project["id"], "media", clip_id="nope")
    with pytest.raises(sqlite3.IntegrityError):
        store.system_change(project["id"], orphan)


def test_failed_write_rolls_back_everything(project):
    def broken(conn):
        conn.execute("UPDATE project SET name='half'")
        store.add_clip(conn, project["id"], "Shot", 1, "recording", 0)
        raise RuntimeError("disk")
    with pytest.raises(RuntimeError):
        store.mutate(project["id"], "r", 1, {"a": 1}, broken)
    assert load(project) == project
    # The request ID was not used up either.
    assert store.mutate(project["id"], "r", 1, {"a": 1}, lambda conn: (None, True))[1]["state_version"] == 2


def test_mutate_replays_before_checking_the_version(project):
    calls = []

    def fn(conn):
        calls.append(1)
        return {"id": "job-1"}, True
    first = store.mutate(project["id"], "r", 1, {"a": 1, "b": 2}, fn, 202)
    assert store.mutate(project["id"], "r", 1, {"b": 2, "a": 1}, fn, 202) == first == (202, {"id": "job-1"})
    assert len(calls) == 1
    with pytest.raises(ApiError) as reused:
        store.mutate(project["id"], "r", 1, {"a": 2}, fn)
    assert reused.value.code == "request_id_reused"
    with pytest.raises(ApiError) as stale:
        store.mutate(project["id"], "new", 1, {"a": 1}, fn)
    assert (stale.value.code, stale.value.current_version) == ("stale_version", 2)


def test_clip_states_and_urls(project):
    clip_id = add(project)
    clip = load(project)["clips"][0]
    assert (clip["status"], clip["eligible"], clip["proxy_url"], clip["thumbnail_url"], clip["frames"]) == (
        "processing", False, None, None, [])
    assert clip["rights"] == {"local": True, "external": False, "public": False} and clip["reason"]
    store.system_change(project["id"], lambda conn: store.update_clip(
        conn, project["id"], clip_id, status="ready", media_version="abc", frame_count=120))
    clip = load(project)["clips"][0]
    base = f"/api/projects/{project['id']}/clips/{clip_id}/media/abc/"
    assert clip["proxy_url"] == base + "proxy.mp4" and clip["thumbnail_url"] == base + "thumb.jpg"
    assert clip["frames"] == [{"ms": ms, "url": f"{base}{ms}.jpg"} for ms in (500, 2000, 3500)]
    with pytest.raises(ValueError):
        store.system_change(project["id"], lambda conn: store.update_clip(conn, project["id"], clip_id, title="x"))


def test_a_late_job_cannot_revive_a_withdrawn_clip(project):
    clip_id = add(project)
    pid = project["id"]
    jobs = []
    store.system_change(pid, lambda conn: jobs.append(store.add_job(conn, pid, "media", clip_id)))
    stopped = []
    store.system_change(pid, lambda conn: stopped.extend(store.withdraw_clip(conn, pid, clip_id)))
    assert stopped == jobs
    for late in (lambda c: store.update_clip(c, pid, clip_id, status="ready"),
                 lambda c: store.add_proposal(c, pid, clip_id, {"suggestion": "repair"})):
        with pytest.raises(ApiError) as error:
            store.system_change(pid, late)
        assert error.value.code == "rights_blocked"
    result = []
    store.system_change(pid, lambda conn: result.append(store.set_job(conn, jobs[0], "done")))
    assert result == [False]


def test_proposal_never_touches_human_fields(project):
    clip_id = add(project, "ready", media_version="abc", frame_count=120)
    pid = project["id"]
    store.system_change(pid, lambda c: store.add_review(
        c, pid, clip_id, status="confirmed", confirmed_tags=["repair", "entry"], basis="Seen", organiser_note="n"))
    store.system_change(pid, lambda c: store.add_proposal(c, pid, clip_id, {"suggestion": "dance"}))
    review = load(project)["clips"][0]["review"]
    assert review == {"proposal": {"suggestion": "dance"}, "confirmed_tags": ["entry", "repair"], "basis": "Seen",
                      "organiser_note": "n", "status": "confirmed"}
    with store.connect() as conn:
        assert len(store.review_history(conn, pid, clip_id)) == 2


def test_jobs_are_scoped_and_recoverable(project):
    other = store.create_project("other", {"m": 2}, "Other", [])[1]
    ids = []
    store.system_change(project["id"], lambda c: ids.append(store.add_job(c, project["id"], "analysis", payload={"k": 1})))
    with store.connect() as conn:
        assert store.job_payload(conn, ids[0]) == (project["id"], {"k": 1})
        assert store.interrupted_jobs(conn) == ids
        assert store.load_job(conn, project["id"], ids[0]) == {
            "id": ids[0], "project_id": project["id"], "type": "analysis", "clip_id": None, "revision_id": None,
            "status": "queued", "error_code": None, "message": "", "output_url": None}
        with pytest.raises(ApiError) as error:
            store.load_job(conn, other["id"], ids[0])
    assert error.value.code == "not_found"
