import asyncio
import json
import os
import sqlite3
import threading
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from api import config, jobs, store
from api.main import app
from conftest import BASE_URL, Editor, error_code

CONFIRM = {"status": "confirmed", "confirmed_tags": ["repair"], "basis": "Organiser confirmed", "organiser_note": "n"}
RIGHTS = {"local": True, "external": False, "public": False}
WITHDRAW = {"local": False, "external": False, "public": False}
FIRST = ["C03", "C05", "C06", "C08", "C10"]
EXPECTED = json.loads((config.REPO / "fixtures" / "expected.json").read_text("utf-8"))


# --- exact shapes ------------------------------------------------------------

def nullable(kind):
    return lambda v: v is None or is_a(v, kind)


def is_a(value, kind):
    if isinstance(kind, dict):
        return isinstance(value, dict) and value.keys() == kind.keys() and all(is_a(value[k], kind[k]) for k in kind)
    if isinstance(kind, list):
        return isinstance(value, list) and all(is_a(v, kind[0]) for v in value)
    if isinstance(kind, type):
        return type(value) is kind
    return kind(value)


def mapping(kind):
    return lambda v: isinstance(v, dict) and all(is_a(x, kind) for x in v.values())


PROPOSAL = {"suggestion": str, "observation": str, "evidence_ms": [int], "needs_review": lambda v: v is True,
            "source": str, "model_id": nullable(str), "prompt_version": str}
REVIEW = {"proposal": nullable(PROPOSAL), "confirmed_tags": [str], "basis": str, "organiser_note": str, "status": str}
CLIP = {"id": str, "title": str, "source_order": int, "media_version": str, "media_kind": str, "first_frame": int,
        "frame_count": int, "status": str, "reason": nullable(str),
        "rights": {"local": bool, "external": bool, "public": bool}, "review": REVIEW,
        "ratings": nullable({"clarity": int, "stability": int, "framing": int}), "q": nullable(int), "eligible": bool,
        "proxy_url": nullable(str), "thumbnail_url": nullable(str), "frames": [{"ms": int, "url": str}], "note": str}
REVISION = {"id": str, "parent_id": nullable(str), "clip_ids": [str], "locks": [str],
            "action": {"type": str, "in": nullable(str), "out": nullable(str), "clip_id": nullable(str),
                       "restored_id": nullable(str)},
            "state_at_save": int, "media_versions": mapping(str), "blocked_ids": [str]}
NUMBER = nullable(lambda v: type(v) in (int, float))
COVERAGE = {"covered": [str], "missing": [str], "other_missing": [str], "candidates": mapping([str]),
            "unresolved_ids": [str], "other_angle_ids": [str], "priority_count": int, "priority_total": int,
            "mean_q": NUMBER}
PROJECT = {"id": str, "name": str, "fps": lambda v: v == 30, "target_frames": lambda v: v == 600, "priorities": [str],
           "state_version": int, "head_id": nullable(str), "approved_revision_id": nullable(str), "clips": [CLIP],
           "revisions": [REVISION], "coverage": COVERAGE, "undo_target_id": nullable(str)}
OPTION = {"incoming": str, "outgoing": str, "clip_ids": [str], "gained": [str], "lost": [str], "rank": list,
          "priority_count": int, "mean_q": NUMBER}


def options(tab, incoming="C01"):
    response = tab.client.get(tab.path + "/options", params={"in": incoming})
    assert response.status_code == 200, response.text
    return response.json()


# --- projects and samples ----------------------------------------------------

def test_empty_project_is_created_listed_and_edited(client):
    made = client.post("/api/projects", json={"request_id": "a", "name": "  My fest ", "priorities": ["repair", "dance"],
                                              "fps": 30, "target_frames": 600})
    assert made.status_code == 201
    project = made.json()
    assert is_a(project, PROJECT)
    assert (project["name"], project["state_version"], project["head_id"], project["clips"]) == ("My fest", 1, None, [])
    assert project["coverage"]["missing"] == ["dance", "repair"] and project["coverage"]["mean_q"] is None
    assert project["coverage"]["candidates"] == {"dance": [], "repair": []}
    assert client.get("/api/projects").json() == {"items": [{"id": project["id"], "name": "My fest", "state_version": 1}]}

    tab = Editor(client, project)
    assert tab.ok("PATCH", "", name="Renamed")["state_version"] == 1
    assert tab.ok("PATCH", "", priorities=[])["state_version"] == 2
    assert client.get(tab.path).json() == tab.project
    assert (tab.project["name"], tab.project["priorities"]) == ("Renamed", [])


@pytest.mark.parametrize("key", ["fest", "theatre"])
def test_reviewed_sample_and_first_cut_match_the_contract(open_sample, key):
    tab = open_sample(key)
    assert is_a(tab.project, PROJECT)
    assert len(tab.project["clips"]) == 12 and all(c["eligible"] and c["reason"] is None for c in tab.project["clips"])
    assert tab.project["head_id"] is None and tab.project["state_version"] == 1 and tab.project["undo_target_id"] is None
    for clip in tab.project["clips"]:
        folder = config.clip_dir(tab.project["id"], clip["id"], clip["media_version"])
        assert len(list(folder.iterdir())) == 5
    tab.draft()
    want = EXPECTED[key]
    assert is_a(tab.project, PROJECT)
    assert tab.head()["clip_ids"] == want["draft"] and tab.head()["state_at_save"] == tab.project["state_version"] == 2
    assert tab.project["coverage"]["mean_q"] == want["mean_q"] and tab.project["coverage"]["missing"] == want["missing"]
    assert tab.project["undo_target_id"] is None, "the first draft has no undo"
    found = options(tab, want["incoming"])
    assert found == {"state_version": 2, "head_id": "r1", "incoming": want["incoming"], "options": want["options"]}
    assert is_a(found["options"], [OPTION])
    assert tab.client.get(tab.path).json() == tab.project, "options must not change anything"


def test_guided_sample_hides_the_answer_until_a_person_confirms(open_sample):
    tab = open_sample(mode="guided")
    clip = tab.clip("C01")
    assert (clip["title"], clip["eligible"], clip["q"]) == ("Projector setup", False, 56)
    assert clip["review"] == {
        "proposal": {"suggestion": "unknown", "observation": "Two people adjust a cable on a projector.",
                     "evidence_ms": [500, 2000, 3500], "needs_review": True, "source": "saved", "model_id": None,
                     "prompt_version": "precomputed-example-1"},
        "confirmed_tags": [], "basis": "", "status": "pending",
        "organiser_note": "They restored the signal before doors opened."}
    assert is_a(tab.project, PROJECT)
    assert "Projector repair" not in json.dumps(tab.project)
    assert tab.project["coverage"]["unresolved_ids"] == ["C01"]
    tab.draft()
    assert tab.project["coverage"]["candidates"]["repair"] == []
    tab.ok("PATCH", "/clips/C01", review=CONFIRM)
    after = tab.clip("C01")
    assert (after["eligible"], after["title"]) == (True, "Projector repair")
    assert after["review"]["proposal"] == clip["review"]["proposal"], "the earlier suggestion stays visible"
    assert tab.project["coverage"]["candidates"]["repair"] == ["C01"]
    history = tab.client.get(tab.path + "/clips/C01/reviews").json()["items"]
    assert [h["review"]["status"] for h in history] == ["pending", "confirmed"] and history[0]["at"].endswith("Z")


def test_guided_is_only_for_the_festival(client, sample_pack):
    response = client.post("/api/samples", json={"request_id": "a", "key": "theatre", "mode": "guided"})
    assert error_code(response, 422) == "invalid_input"


@pytest.mark.parametrize("damage", ["manifest", "missing", "changed"])
def test_a_damaged_pack_is_refused_and_leaves_nothing(client, sample_pack, damage):
    proxy = next((sample_pack / "fest" / "C07").rglob("proxy.mp4"))
    if damage == "manifest":
        (sample_pack / "manifest.json").unlink()
    elif damage == "missing":
        (proxy.parent / "2000.jpg").unlink()
    else:
        proxy.write_bytes(b"other")
    body = {"request_id": "a", "key": "fest", "mode": "reviewed"}
    response = client.post("/api/samples", json=body)
    assert error_code(response, 503) == "sample_unavailable" and str(sample_pack) not in response.text
    assert client.get("/api/projects").json() == {"items": []}
    assert not list((config.runtime() / "media").glob("*/*/*"))


def test_real_footage_uses_the_operators_ratings(client, sample_pack):
    path = sample_pack / "manifest.json"
    manifest = json.loads(path.read_text("utf-8"))
    ratings = {"clarity": 2, "stability": 4, "framing": 1}
    pack = manifest["packs"]["fest"]
    pack["media_kind"] = "recording"
    for entry in pack["clips"].values():
        entry["ratings"] = ratings
    path.write_text(json.dumps(manifest), "utf-8")
    made = client.post("/api/samples", json={"request_id": "a", "key": "fest", "mode": "reviewed"}).json()
    for clip in made["clips"]:
        assert (clip["media_kind"], clip["ratings"], clip["q"]) == ("recording", ratings, 48)
        assert "operator" in clip["review"]["basis"]

    guided = client.post("/api/samples", json={"request_id": "g", "key": "fest", "mode": "guided"})
    assert error_code(guided, 503) == "sample_unavailable", "the saved observation describes the drawing"

    del pack["clips"]["C04"]["ratings"]
    path.write_text(json.dumps(manifest), "utf-8")
    response = client.post("/api/samples", json={"request_id": "b", "key": "fest", "mode": "reviewed"})
    assert error_code(response, 503) == "sample_unavailable", "never fall back to the drawings' scores"


def test_samples_are_independent(open_sample):
    one, two = open_sample(), open_sample()
    one.draft()
    assert one.project["id"] != two.project["id"]
    assert two.client.get(two.path).json()["revisions"] == []


# --- decisions ---------------------------------------------------------------

def test_apply_undo_and_restart(fest):
    fest.draft()
    fest.revise("swap", incoming="C01", outgoing="C06")
    coverage = fest.project["coverage"]
    assert (coverage["mean_q"], coverage["priority_count"], fest.project["undo_target_id"]) == (86.4, 4, "r1")
    assert fest.head()["action"] == {"type": "swap", "in": "C01", "out": "C06", "clip_id": None, "restored_id": None}
    fest.revise("undo")
    assert fest.head()["clip_ids"] == FIRST and fest.head()["action"]["restored_id"] == "r1"
    assert fest.project["undo_target_id"] is None
    fest.revise("swap", incoming="C01", outgoing="C08")
    assert (fest.project["coverage"]["mean_q"], fest.project["coverage"]["priority_count"]) == (86.8, 3)
    fest.ok("PATCH", "/clips/C01", note="Ask who fixed it")

    with TestClient(app, base_url=BASE_URL) as restarted:
        fest.client = restarted
        assert restarted.get(fest.path).json() == fest.project
        assert fest.clip("C01")["note"] == "Ask who fixed it"
        fest.revise("undo")
        assert fest.head()["clip_ids"] == FIRST
        assert [r["id"] for r in fest.project["revisions"]] == ["r1", "r2", "r3", "r4", "r5"]
        assert [r["parent_id"] for r in fest.project["revisions"]] == [None, "r1", "r2", "r3", "r4"]


def test_undo_walks_back_without_toggling(fest):
    fest.draft()
    fest.revise("lock", clip_id="C08")
    fest.revise("swap", incoming="C01", outgoing="C06")
    fest.revise("lock", clip_id="C01")
    for target, locks in (("r3", ["C08"]), ("r2", ["C08"]), ("r1", [])):
        assert fest.project["undo_target_id"] == target
        fest.revise("undo")
        assert (fest.head()["locks"], fest.head()["action"]["restored_id"]) == (locks, target)
    assert fest.project["undo_target_id"] is None
    assert error_code(fest.send("POST", "/revisions", operation="undo"), 422) == "invalid_choice"


def test_locks_change_the_options_and_survive_a_redraft(fest):
    fest.draft()
    fest.revise("lock", clip_id="C06")
    assert options(fest)["options"][0]["outgoing"] == "C05"
    assert error_code(fest.send("POST", "/revisions", operation="swap", incoming="C01", outgoing="C06"), 422) == "invalid_choice"
    for clip_id in ("C03", "C05", "C08", "C10"):
        fest.revise("lock", clip_id=clip_id)
    assert options(fest)["options"] == [] and fest.head()["locks"] == FIRST
    fest.revise("unlock", clip_id="C03")
    assert error_code(fest.send("POST", "/draft", locked_ids=["C06"]), 422) == "invalid_choice"
    fest.draft("C10", "C05", "C06", "C08")
    assert fest.head()["locks"] == ["C05", "C06", "C08", "C10"]


@pytest.mark.parametrize("body", [
    {"operation": "swap", "incoming": "C99", "outgoing": "C06"}, {"operation": "swap", "incoming": "C05", "outgoing": "C06"},
    {"operation": "swap", "incoming": "C01", "outgoing": "C02"}, {"operation": "lock", "clip_id": "C01"},
    {"operation": "unlock", "clip_id": "C06"}, {"operation": "undo"}])
def test_bad_choices_change_nothing(fest, body):
    fest.draft()
    assert error_code(fest.send("POST", "/revisions", **body), 422) == "invalid_choice"
    assert fest.client.get(fest.path).json() == fest.project


def test_nothing_to_decide_before_the_first_draft(fest):
    assert error_code(fest.client.get(fest.path + "/options?in=C01"), 422) == "invalid_choice"
    assert error_code(fest.send("POST", "/revisions", operation="lock", clip_id="C05"), 422) == "invalid_choice"
    assert error_code(fest.send("POST", "/draft", locked_ids=["C05"]), 422) == "invalid_choice"
    assert error_code(fest.send("POST", "/approve", revision_id="r1"), 422) == "invalid_choice"


def test_four_eligible_shots_are_not_enough(fest):
    for number in range(1, 9):
        fest.ok("PATCH", f"/clips/C{number:02d}", ratings=None)
    response = fest.send("POST", "/draft", locked_ids=[])
    assert error_code(response, 422) == "insufficient_clips" and "4" in response.json()["error"]["message"]


@pytest.mark.parametrize("path, change", [
    ("", {"priorities": ["dance"]}), ("/clips/C05", {"ratings": {"clarity": 1, "stability": 1, "framing": 1}}),
    ("/clips/C05", {"source_order": 40}), ("/clips/C05", {"rights": RIGHTS | {"public": True}}),
    ("/clips/C05", {"review": CONFIRM})])
def test_decision_changes_clear_approval(fest, path, change):
    fest.draft()
    assert fest.ok("POST", "/approve", revision_id="r1")["approved_revision_id"] == "r1"
    version = fest.project["state_version"]
    fest.ok("PATCH", path, **change)
    assert (fest.project["state_version"], fest.project["approved_revision_id"]) == (version + 1, None)
    assert fest.head()["clip_ids"] == FIRST, "history keeps its order until a deliberate edit"


def test_notes_and_names_keep_approval(fest):
    fest.draft()
    fest.ok("POST", "/approve", revision_id="r1")
    version = fest.project["state_version"]
    fest.ok("PATCH", "/clips/C05", note="n" * 500)
    fest.ok("PATCH", "", name="New")
    assert (fest.project["state_version"], fest.project["approved_revision_id"]) == (version, "r1")


def test_only_the_current_cut_can_be_approved(fest):
    fest.draft()
    fest.revise("lock", clip_id="C05")
    assert error_code(fest.send("POST", "/approve", revision_id="r1"), 422) == "invalid_choice"


def test_a_tag_change_makes_the_head_unplayable_then_recovers(fest):
    fest.draft()
    fest.ok("PATCH", "/clips/C06", review={"status": "unsure", "confirmed_tags": [], "basis": "", "organiser_note": ""})
    assert fest.head()["blocked_ids"] == ["C06"] and fest.project["coverage"]["mean_q"] is None
    assert error_code(fest.send("POST", "/approve", revision_id="r1"), 422) == "invalid_choice"
    assert error_code(fest.client.get(fest.path + "/options?in=C01"), 422) == "invalid_choice"
    fest.ok("PATCH", "/clips/C06", review=CONFIRM | {"confirmed_tags": ["welcome", "dance"]})
    assert fest.head()["blocked_ids"] == [] and fest.clip("C06")["review"]["confirmed_tags"] == ["dance", "welcome"]


# --- withdrawal --------------------------------------------------------------

def test_withdrawal_redacts_and_leaves_a_way_out(fest, monkeypatch):
    calls = []
    monkeypatch.setattr(jobs, "cancel", lambda ids: calls.append(("cancel", list(ids))))
    monkeypatch.setattr(jobs, "purge_clip", lambda p, c: calls.append(("purge", c)))
    fest.draft()
    fest.revise("lock", clip_id="C05")
    fest.revise("lock", clip_id="C06")
    first = {"review": CONFIRM | {"organiser_note": "private words", "basis": "private basis"}}
    fest.ok("PATCH", "/clips/C06", request_id="words", **first)
    words_version = fest.project["state_version"] - 1
    fest.ok("PATCH", "/clips/C06", note="private note")
    fest.ok("POST", "/approve", revision_id=fest.project["head_id"])
    calls.clear()
    fest.ok("PATCH", "/clips/C06", request_id="out", rights=WITHDRAW)
    assert [c[0] for c in calls] == ["cancel", "purge"]

    clip = fest.clip("C06")
    assert is_a(fest.project, PROJECT)
    assert (clip["status"], clip["eligible"], clip["proxy_url"], clip["thumbnail_url"], clip["frames"], clip["note"],
            clip["ratings"], clip["rights"]) == ("withdrawn", False, None, None, [], "", None, WITHDRAW)
    assert fest.project["approved_revision_id"] is None and fest.head()["blocked_ids"] == ["C06"]
    replay = fest.client.patch(fest.path + "/clips/C06", json={"request_id": "words", "base_version": words_version, **first})
    assert replay.status_code == 200
    seen = replay.text + fest.client.get(fest.path).text + fest.client.get(fest.path + "/clips/C06/reviews").text
    assert "private" not in seen
    assert clip["title"] == "Withdrawn clip" and "Dance close" not in seen
    with store.connect() as conn:
        events = [r["event"] for r in conn.execute("SELECT event FROM permission_audit WHERE clip_id='C06' ORDER BY seq")]
        assert events == ["rights", "withdrawn"]
        tables = [r["name"] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")]
        kept = "".join(str(tuple(r)) for t in tables for r in conn.execute(f"SELECT * FROM {t} WHERE project_id=?"
                       if t not in ("project", "sqlite_sequence") else f"SELECT *, ? FROM {t}", (fest.project["id"],)))
        assert "private" not in kept and "Dance close" not in kept

    assert error_code(fest.send("PATCH", "/clips/C06", rights=RIGHTS), 403) == "rights_blocked"
    assert error_code(fest.send("PATCH", "/clips/C06", note="again"), 403) == "rights_blocked"
    assert fest.project["undo_target_id"] is None
    assert error_code(fest.send("POST", "/revisions", operation="undo"), 403) == "rights_blocked"
    assert error_code(fest.send("POST", "/approve", revision_id=fest.project["head_id"]), 403) == "rights_blocked"
    assert error_code(fest.send("POST", "/draft", locked_ids=["C05", "C06"]), 422) == "invalid_choice"

    before = fest.client.get(fest.path).json()
    fest.revise("unlock", clip_id="C06")
    assert fest.head()["locks"] == ["C05"]
    fest.draft("C05")
    assert "C06" not in fest.head()["clip_ids"] and "C05" in fest.head()["clip_ids"] and not fest.head()["blocked_ids"]
    assert before["revisions"] == fest.project["revisions"][:len(before["revisions"])], "history is immutable"


def withdrawn_text_on_disk():
    raw = b"".join(f.read_bytes() for f in config.runtime().glob("app.sqlite3*") if not f.name.endswith("-shm"))
    return [text for text in (b"private words", b"private note", b"Dance close") if text in raw]


def test_withdrawn_text_leaves_the_database_files(fest):
    fest.ok("PATCH", "/clips/C06", note="private note", review=CONFIRM | {"organiser_note": "private words"})
    held = sqlite3.connect(config.db_path(), isolation_level=None)  # an open connection stops SQLite tidying by itself
    try:
        held.execute("BEGIN")
        held.execute("SELECT * FROM clip").fetchall()
        assert withdrawn_text_on_disk()
        fest.ok("PATCH", "/clips/C06", rights=WITHDRAW)
        assert withdrawn_text_on_disk(), "a busy reader delays the cleanup"
        held.execute("ROLLBACK")
        store.init()
        assert withdrawn_text_on_disk() == []

        fest.ok("PATCH", "/clips/C05", note="private note")
        assert withdrawn_text_on_disk() == [b"private note"]
        fest.ok("PATCH", "/clips/C05", rights=WITHDRAW)
        assert withdrawn_text_on_disk() == []
    finally:
        held.close()


def test_a_redraft_may_keep_only_the_working_locks(fest):
    fest.draft()
    fest.revise("lock", clip_id="C05")
    fest.revise("lock", clip_id="C06")
    fest.ok("PATCH", "/clips/C06", rights=WITHDRAW)
    fest.draft("C05")
    assert fest.head()["locks"] == ["C05"] and "C06" not in fest.head()["clip_ids"]


def test_withdrawing_twice_is_safe(fest):
    fest.ok("PATCH", "/clips/C01", rights=WITHDRAW)
    folder = config.clip_dir(fest.project["id"], "C01", fest.clip("C01")["media_version"])
    assert not folder.exists(), "the real purge ran"
    fest.ok("PATCH", "/clips/C01", rights=WITHDRAW)
    assert fest.clip("C01")["status"] == "withdrawn"


# --- retries and conflicts ---------------------------------------------------

def test_a_retry_repeats_nothing(fest):
    fest.draft()
    body = {"request_id": "swap", "base_version": 2, "operation": "swap", "incoming": "C01", "outgoing": "C06"}
    first = fest.client.post(fest.path + "/revisions", json=body)
    again = fest.client.post(fest.path + "/revisions", json=body)
    assert first.status_code == again.status_code == 201 and first.json() == again.json()
    assert len(again.json()["revisions"]) == 2
    changed = fest.client.post(fest.path + "/revisions", json=body | {"outgoing": "C08"})
    assert error_code(changed, 409) == "request_id_reused"
    other_path = fest.client.post(fest.path + "/approve", json={"request_id": "swap", "base_version": 3, "revision_id": "r2"})
    assert error_code(other_path, 409) == "request_id_reused"
    stale = fest.client.post(fest.path + "/revisions", json=body | {"request_id": "late"})
    assert error_code(stale, 409) == "stale_version" and stale.json()["error"]["current_version"] == 3


def test_creation_ids_are_global_and_project_ids_are_not(client, sample_pack):
    body = {"request_id": "same", "name": "One", "priorities": []}
    first, again = client.post("/api/projects", json=body), client.post("/api/projects", json=body)
    assert (again.status_code, again.json()) == (201, first.json())
    assert error_code(client.post("/api/projects", json=body | {"name": "Two"}), 409) == "request_id_reused"
    sample = client.post("/api/samples", json={"request_id": "same", "key": "fest", "mode": "reviewed"})
    assert error_code(sample, 409) == "request_id_reused"
    two = client.post("/api/projects", json=body | {"request_id": "other"}).json()
    for project in (first.json(), two):
        assert client.patch(f"/api/projects/{project['id']}",
                            json={"request_id": "same", "base_version": 1, "name": "N"}).status_code == 200
    assert len(client.get("/api/projects").json()["items"]) == 2


def race(*calls):
    barrier, results = threading.Barrier(len(calls)), [None] * len(calls)

    def run(index, call):
        barrier.wait()
        results[index] = call()
    threads = [threading.Thread(target=run, args=item) for item in enumerate(calls)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    return results


def test_two_clients_cannot_both_win(fest):
    fest.draft()
    second = Editor(TestClient(app, base_url=BASE_URL), fest.project)
    for _ in range(10):
        saved = len(fest.project["revisions"])
        incoming = "C02" if "C01" in fest.head()["clip_ids"] else "C01"
        outgoing = fest.head()["clip_ids"][:2]
        results = race(
            lambda: fest.send("POST", "/revisions", operation="swap", incoming=incoming, outgoing=outgoing[0]),
            lambda: second.send("POST", "/revisions", operation="swap", incoming=incoming, outgoing=outgoing[1]))
        assert sorted(r.status_code for r in results) == [201, 409]
        assert error_code(next(r for r in results if r.status_code == 409), 409) == "stale_version"
        fest.project = second.project = fest.client.get(fest.path).json()
        assert len(fest.project["revisions"]) == saved + 1
        fest.draft()
        second.project = fest.project


def test_the_same_request_sent_twice_at_once_saves_once(fest):
    fest.draft()
    body = {"request_id": "x", "base_version": 2, "operation": "lock", "clip_id": "C05"}
    results = race(*[lambda: TestClient(app, base_url=BASE_URL).post(fest.path + "/revisions", json=body)] * 4)
    assert [r.status_code for r in results] == [201] * 4 and all(r.json() == results[0].json() for r in results)
    assert len(results[0].json()["revisions"]) == 2


# --- refusals ----------------------------------------------------------------

INVALID_PATCHES = [
    ("", {}), ("", {"name": None}), ("", {"name": "   "}), ("", {"name": "x" * 101}), ("", {"name": "a", "head_id": "SECRET"}),
    ("", {"name": "\ud800"}), ("", {"priorities": ["dance", "dance"]}), ("", {"priorities": ["SECRET"]}),
    ("", {"base_version": True, "name": "a"}), ("", {"base_version": "1", "name": "a"}), ("", {"base_version": 1.0, "name": "a"}),
    ("", {"request_id": "", "name": "a"}), ("", {"request_id": "x" * 101, "name": "a"}),
    ("/clips/C01", {"title": "SECRET"}), ("/clips/C01", {"q": 100}), ("/clips/C01", {"note": "x" * 501}),
    ("/clips/C01", {"source_order": 0}), ("/clips/C01", {"source_order": 10 ** 30}), ("/clips/C01", {"source_order": True}),
    ("/clips/C01", {"ratings": {"clarity": 5, "stability": 5}}), ("/clips/C01", {"ratings": {"clarity": 6, "stability": 5, "framing": 5}}),
    ("/clips/C01", {"ratings": {"clarity": True, "stability": 5, "framing": 5}}), ("/clips/C01", {"rights": None}),
    ("/clips/C01", {"rights": {"local": 1, "external": False, "public": False}}), ("/clips/C01", {"rights": {"local": True}}),
    ("/clips/C01", {"review": CONFIRM | {"confirmed_tags": []}}), ("/clips/C01", {"review": CONFIRM | {"status": "unsure"}}),
    ("/clips/C01", {"review": CONFIRM | {"confirmed_tags": ["unknown"]}}), ("/clips/C01", {"review": CONFIRM | {"proposal": None}}),
    ("/clips/C01", {"review": CONFIRM | {"basis": "x" * 501}}), ("/clips/C01", {"review": {"status": "pending"}})]


def test_invalid_patches_are_refused_without_echo(fest):
    for path, change in INVALID_PATCHES:
        response = fest.client.request("PATCH", fest.path + path, headers={"content-type": "application/json"},
                                       content=json.dumps({"base_version": 1, "request_id": "r"} | change))
        assert error_code(response, 422) == "invalid_input", change
        assert "SECRET" not in response.text
    assert fest.client.get(fest.path).json() == fest.project


def test_other_invalid_bodies(fest):
    post = lambda path, **kw: fest.client.post(fest.path + path, **kw)
    mutation = {"base_version": 1, "request_id": "r"}
    for response in (post("/revisions", json=mutation | {"operation": "SECRET"}), post("/revisions", json=mutation),
                     post("/revisions", json=mutation | {"operation": "undo", "SECRET": "C01"}),
                     post("/draft", json=mutation), post("/draft", json=mutation | {"locked_ids": ["C05", "C05"]}),
                     post("/draft", content=b"{SECRET", headers={"content-type": "application/json"}), post("/draft"),
                     fest.client.get(fest.path + "/options"),
                     fest.client.post("/api/projects", json={"request_id": "a", "name": "a", "priorities": [], "fps": 25})):
        assert error_code(response, 422) == "invalid_input" and "SECRET" not in response.text


def test_unknown_things_are_json_404(fest, open_sample):
    other = open_sample("theatre")
    pid = fest.project["id"]
    for path in ("/api/projects/nope", "/api/nope", f"/api/projects/{pid}/jobs/nope", f"/api/projects/{pid}/clips/T01/reviews",
                 "/api/projects/nope/options?in=C01"):
        assert error_code(fest.client.get(path), 404) == "not_found"
    assert error_code(fest.send("PATCH", "/clips/T01", note="x"), 404) == "not_found"
    jobs_made = []
    store.system_change(other.project["id"], lambda c: jobs_made.append(store.add_job(c, other.project["id"], "analysis")))
    assert other.client.get(f"{other.path}/jobs/{jobs_made[0]}").json()["status"] == "queued"
    assert error_code(fest.client.get(f"{fest.path}/jobs/{jobs_made[0]}"), 404) == "not_found"


@pytest.mark.parametrize("headers, allowed", [
    ({"host": "evil.example"}, False), ({"host": "127.0.0.1.evil.example"}, False), ({"host": "localhost:9000"}, True),
    ({"origin": "http://evil.example"}, False), ({"origin": "null"}, False), ({"origin": "http://127.0.0.1:9999"}, False),
    ({"origin": BASE_URL}, True), ({"origin": "http://localhost:5173"}, True), ({}, True)])
def test_host_and_origin(client, headers, allowed):
    response = client.post("/api/projects", json={"request_id": "a", "name": "a", "priorities": []}, headers=headers)
    if allowed:
        assert response.status_code == 201
    else:
        assert error_code(response, 403) == "origin_blocked"
        assert client.get("/api/projects").json() == {"items": []}


def test_an_unexpected_error_is_generic_and_not_logged_in_detail(client, monkeypatch, caplog):
    def explode(_conn):
        raise RuntimeError(r"C:\Users\someone\secret.db")
    monkeypatch.setattr(store, "list_projects", explode)
    response = client.get("/api/projects")
    assert error_code(response, 500) == "internal"
    assert "secret" not in response.text + caplog.text and "RuntimeError at test_routes.py" in caplog.text
    assert response.headers["cache-control"] == "no-store"


@pytest.mark.parametrize("content_type", [b"application/json", b"multipart/form-data; boundary=x"])
def test_an_oversized_chunked_body_stops_being_read_at_the_limit(client, content_type):
    # Straight to the ASGI app: TestClient would collect the whole body first.
    scope = {"type": "http", "http_version": "1.1", "method": "POST", "scheme": "http", "path": "/api/projects",
             "raw_path": b"/api/projects", "query_string": b"", "root_path": "", "client": ("127.0.0.1", 1),
             "server": ("127.0.0.1", 8000), "headers": [(b"host", b"127.0.0.1:8000"), (b"content-type", content_type)]}
    asked, sent = [], []

    async def receive():
        asked.append(1)
        return {"type": "http.request", "body": b" " * 65536, "more_body": len(asked) < 1600}

    async def send(message):
        sent.append(message)
    asyncio.run(app(scope, receive, send))
    assert sent[0]["status"] == 413 and json.loads(sent[1]["body"])["error"]["code"] == "too_large"
    assert len(asked) == 17, "16 chunks fit in 1 MiB"


def test_no_reply_can_be_framed(client, monkeypatch):
    def explode(_conn):
        raise RuntimeError
    monkeypatch.setattr(store, "list_projects", explode)
    for path, headers in (("/api/health", {}), ("/api/nope", {}), ("/api/projects", {}), ("/", {}),
                          ("/demo/manifest.json", {}), ("/api/health", {"host": "evil.example"})):
        response = client.get(path, headers=headers)
        assert response.headers["x-frame-options"] == "DENY"
        assert response.headers["content-security-policy"] == "frame-ancestors 'none'"


# --- exports as the store sees them -----------------------------------------

def test_an_export_link_lives_only_while_it_is_authorised(fest):
    fest.draft()
    fest.ok("POST", "/approve", revision_id="r1")
    pid, made = fest.project["id"], {}

    def finished(conn):
        for audience in ("local", "public"):
            made[audience] = store.add_job(conn, pid, "edl", revision_id="r1", payload={"audience": audience})
            store.set_job(conn, made[audience], "done")
    store.system_change(pid, finished, bump=False)
    url = lambda audience: fest.client.get(f"{fest.path}/jobs/{made[audience]}").json()["output_url"]
    assert url("local") == f"{fest.path}/jobs/{made['local']}/download" and url("public") is None
    fest.revise("lock", clip_id="C05")
    assert url("local") is None
    assert fest.client.get(f"{fest.path}/jobs/{made['local']}").json()["status"] == "cancelled"


def test_shutdown_does_not_freeze_a_worker_that_needs_the_event_loop(runtime, monkeypatch):
    stop, replies = jobs.stop, []

    def stop_while_a_worker_calls_the_app():
        worker = threading.Thread(target=lambda: replies.append(running.get("/api/health").status_code), daemon=True)
        worker.start()
        worker.join(5)
        stop()
    monkeypatch.setattr(jobs, "stop", stop_while_a_worker_calls_the_app)
    with TestClient(app, base_url=BASE_URL) as running:
        pass
    assert replies == [200]


# --- examples for the interface owner ---------------------------------------

def test_examples_match_the_running_server(client, sample_pack):
    """api/examples/ holds real exchanges. Rewrite them with MC_WRITE_EXAMPLES=1. Media here is test-only."""
    seen = []

    def call(name, method, path, body=None):
        response = client.request(method, path, json=body)
        seen.append((name, {"request": {"method": method, "path": path, "body": body},
                            "response": {"status": response.status_code, "body": response.json()}}))
        return response.json()

    call("health", "GET", "/api/health")
    call("create-project", "POST", "/api/projects",
         {"request_id": "create-01", "name": "My event", "priorities": ["repair", "dance"], "fps": 30, "target_frames": 600})
    project = call("open-guided-sample", "POST", "/api/samples", {"request_id": "open-01", "key": "fest", "mode": "guided"})
    base = f"/api/projects/{project['id']}"
    call("confirm-review", "PATCH", base + "/clips/C01", {"base_version": 1, "request_id": "review-01", "review": {
        "status": "confirmed", "confirmed_tags": ["repair"], "basis": "Organiser confirmed",
        "organiser_note": "They restored the signal before doors opened."}})
    call("review-history", "GET", base + "/clips/C01/reviews")
    call("first-draft", "POST", base + "/draft", {"base_version": 2, "request_id": "draft-01", "locked_ids": []})
    call("options", "GET", base + "/options?in=C01")
    call("lock", "POST", base + "/revisions", {"base_version": 3, "request_id": "lock-01", "operation": "lock", "clip_id": "C08"})
    call("swap", "POST", base + "/revisions",
         {"base_version": 4, "request_id": "swap-01", "operation": "swap", "incoming": "C01", "outgoing": "C06"})
    call("undo", "POST", base + "/revisions", {"base_version": 5, "request_id": "undo-01", "operation": "undo"})
    call("approve", "POST", base + "/approve", {"base_version": 6, "request_id": "approve-01", "revision_id": "r4"})
    call("withdraw-clip", "PATCH", base + "/clips/C05",
         {"base_version": 7, "request_id": "withdraw-01", "rights": {"local": False, "external": False, "public": False}})
    call("error-stale-version", "POST", base + "/draft", {"base_version": 2, "request_id": "draft-02", "locked_ids": []})
    call("error-request-id-reused", "POST", base + "/draft", {"base_version": 8, "request_id": "draft-01", "locked_ids": ["C08"]})
    call("error-rights-blocked", "PATCH", base + "/clips/C05",
         {"base_version": 8, "request_id": "regrant-01", "rights": {"local": True, "external": False, "public": False}})
    call("error-invalid-input", "PATCH", base, {"base_version": 8, "request_id": "name-01", "name": ""})
    call("error-not-found", "GET", base + "/jobs/unknown")

    folder = Path(config.REPO / "api" / "examples")
    actual = {}
    for number, (name, exchange) in enumerate(seen, 1):
        text = json.dumps(exchange, indent=2, sort_keys=True).replace(project["id"], "p1")
        text = text.replace(seen[1][1]["response"]["body"]["id"], "p2")
        for item in seen[4][1]["response"]["body"]["items"]:
            text = text.replace(item["at"], "2026-01-01T09:00:00.000Z")
        actual[f"{number:02d}-{name}.json"] = text + "\n"
    if os.environ.get("MC_WRITE_EXAMPLES") == "1":
        for old in folder.glob("*.json"):
            old.unlink()
        for name, text in actual.items():
            (folder / name).write_text(text, "utf-8", newline="\n")
    assert actual == {f.name: f.read_text("utf-8") for f in folder.glob("*.json")}
