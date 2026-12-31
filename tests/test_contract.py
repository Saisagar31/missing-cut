"""Black-box contract tests, written from MISSING_CUT.md sections 3, 4 and 6."""
import itertools
import json
import subprocess
import threading
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

BASE = "http://127.0.0.1:8000"
FEST_CUT = ["C03", "C05", "C06", "C08", "C10"]
A_CUT = ["C01", "C03", "C05", "C08", "C10"]
B_CUT = ["C01", "C03", "C05", "C06", "C10"]
PRIORITIES = ["repair", "dance", "reaction", "award"]
EXPECTED = json.loads((Path(__file__).resolve().parents[1] / "fixtures" / "expected.json").read_text("utf-8"))
_ids = itertools.count()


def rid():
    return f"t-{next(_ids)}-{time.time_ns()}"


# ---------------------------------------------------------------- shape checker

def _keys(obj, names):
    assert isinstance(obj, dict), obj
    assert set(obj) == set(names.split()), f"keys {sorted(obj)} != {sorted(names.split())}"


def _int(v):
    assert type(v) is int, repr(v)


def _str(v, nullable=False):
    assert isinstance(v, str) or (nullable and v is None), repr(v)


def _set(v):
    assert isinstance(v, list) and all(isinstance(x, str) for x in v), v
    assert v == sorted(set(v)), f"not a sorted unique set: {v}"


def _num(v, nullable=False):
    assert (nullable and v is None) or type(v) in (int, float), repr(v)


def check_review(r):
    _keys(r, "proposal confirmed_tags basis organiser_note status")
    _set(r["confirmed_tags"])
    _str(r["basis"])
    _str(r["organiser_note"])
    assert r["status"] in ("pending", "unsure", "confirmed")
    if r["status"] != "confirmed":
        assert r["confirmed_tags"] == []
    p = r["proposal"]
    if p is not None:
        _keys(p, "suggestion observation evidence_ms needs_review source model_id prompt_version")
        _str(p["suggestion"])
        _str(p["observation"])
        for ms in p["evidence_ms"]:
            _int(ms)
        assert p["needs_review"] is True and p["source"] in ("saved", "gemini")
        _str(p["model_id"], True)
        _str(p["prompt_version"])


def check_clip(c):
    _keys(c, "id title source_order media_version media_kind first_frame frame_count status reason rights "
             "review ratings q eligible proxy_url thumbnail_url frames note")
    for k in ("id", "title", "media_version", "note"):
        _str(c[k])
    for k in ("source_order", "first_frame", "frame_count"):
        _int(c[k])
    assert c["media_kind"] in ("illustration", "recording")
    assert c["status"] in ("processing", "ready", "failed", "withdrawn")
    _str(c["reason"], True)
    _keys(c["rights"], "local external public")
    assert all(type(v) is bool for v in c["rights"].values())
    check_review(c["review"])
    if c["ratings"] is None:
        assert c["q"] is None
    else:
        _keys(c["ratings"], "clarity stability framing")
        for v in c["ratings"].values():
            _int(v)
            assert 1 <= v <= 5
        _int(c["q"])
        r = c["ratings"]
        assert c["q"] == 10 * r["clarity"] + 6 * r["stability"] + 4 * r["framing"]
    assert type(c["eligible"]) is bool
    for k in ("proxy_url", "thumbnail_url"):
        _str(c[k], True)
        assert c[k] is None or c[k].startswith("/api/"), c[k]
    for f in c["frames"]:
        _keys(f, "ms url")
        _int(f["ms"])
        assert f["url"].startswith("/api/")


def check_coverage(c):
    _keys(c, "covered missing other_missing candidates unresolved_ids other_angle_ids priority_count priority_total mean_q")
    for k in ("covered", "missing", "other_missing", "unresolved_ids"):
        _set(c[k])
    assert isinstance(c["candidates"], dict)
    for ids in c["candidates"].values():
        assert isinstance(ids, list) and len(ids) == len(set(ids))
    _int(c["priority_count"])
    _int(c["priority_total"])
    _num(c["mean_q"], True)


def check_revision(r):
    _keys(r, "id parent_id clip_ids locks action state_at_save media_versions blocked_ids")
    _str(r["id"])
    _str(r["parent_id"], True)
    assert len(r["clip_ids"]) == 5 == len(set(r["clip_ids"]))
    _set(r["locks"])
    assert set(r["locks"]) <= set(r["clip_ids"])
    a = r["action"]
    _keys(a, "type in out clip_id restored_id")
    assert a["type"] in ("draft", "swap", "lock", "unlock", "undo")
    for k in ("in", "out", "clip_id", "restored_id"):
        _str(a[k], True)
    _int(r["state_at_save"])
    assert set(r["media_versions"]) == set(r["clip_ids"])
    assert all(isinstance(v, str) for v in r["media_versions"].values())
    _set(r["blocked_ids"])


def check_project(p):
    _keys(p, "id name fps target_frames priorities state_version head_id approved_revision_id clips revisions "
             "coverage undo_target_id")
    _str(p["id"])
    _str(p["name"])
    assert (p["fps"], p["target_frames"]) == (30, 600)
    _int(p["fps"])
    _int(p["target_frames"])
    _int(p["state_version"])
    assert len(p["priorities"]) == len(set(p["priorities"]))
    for k in ("head_id", "approved_revision_id", "undo_target_id"):
        _str(p[k], True)
    for c in p["clips"]:
        check_clip(c)
    order = [(c["source_order"], c["id"]) for c in p["clips"]]
    assert order == sorted(order), "clips not in source order"
    for r in p["revisions"]:
        check_revision(r)
    ids = [r["id"] for r in p["revisions"]]
    assert len(ids) == len(set(ids))
    assert p["head_id"] is None or p["head_id"] in ids
    check_coverage(p["coverage"])
    # other angles are a candidate list: "preserve source order for clips and candidate lists"
    angles = p["coverage"]["other_angle_ids"]
    assert angles == [c["id"] for c in p["clips"] if c["id"] in angles]
    return p


def check_options(o):
    _keys(o, "state_version head_id incoming options")
    _int(o["state_version"])
    _str(o["head_id"])
    _str(o["incoming"])
    for x in o["options"]:
        _keys(x, "incoming outgoing clip_ids gained lost rank priority_count mean_q")
        _set(x["gained"])
        _set(x["lost"])
        assert len(x["rank"]) == 4
        for v in x["rank"][:3]:
            _int(v)
        _str(x["rank"][3])
        _int(x["priority_count"])
        _num(x["mean_q"])
    assert [x["rank"] for x in o["options"]] == sorted(x["rank"] for x in o["options"])
    return o


def check_job(j):
    _keys(j, "id project_id type clip_id revision_id status error_code message output_url")
    _str(j["id"])
    _str(j["project_id"])
    assert j["type"] in ("media", "analysis", "edl", "mp4")
    for k in ("clip_id", "revision_id", "error_code", "output_url"):
        _str(j[k], True)
    assert j["status"] in ("queued", "running", "done", "failed", "cancelled")
    _str(j["message"])
    if j["output_url"] is not None:
        assert j["status"] == "done" and j["type"] in ("edl", "mp4")
    return j


def err(res, status, code=None):
    assert res.status_code == status, f"{res.status_code} {res.text[:400]}"
    body = res.json()
    assert set(body) == {"error"}, body
    e = body["error"]
    assert set(e) - {"current_version"} == {"code", "message"}, e
    if code:
        assert e["code"] == code, e
    return e


# ---------------------------------------------------------------- helpers

def sample(client, key="fest", mode="reviewed"):
    res = client.post("/api/samples", json={"request_id": rid(), "key": key, "mode": mode})
    assert res.status_code == 201, res.text
    return check_project(res.json())


def get(client, p):
    res = client.get(f"/api/projects/{p['id']}")
    assert res.status_code == 200, res.text
    return check_project(res.json())


def body(p, **kw):
    return {"base_version": p["state_version"], "request_id": rid(), **kw}


def post(client, p, path, status=201, **kw):
    res = client.post(f"/api/projects/{p['id']}/{path}", json=body(p, **kw))
    assert res.status_code == status, res.text
    return res


def draft(client, p, locks=()):
    return check_project(post(client, p, "draft", locked_ids=list(locks)).json())


def rev(client, p, operation, **kw):
    return check_project(post(client, p, "revisions", operation=operation, **kw).json())


def patch(client, p, clip=None, **kw):
    url = f"/api/projects/{p['id']}" + (f"/clips/{clip}" if clip else "")
    res = client.patch(url, json=body(p, **kw))
    assert res.status_code == 200, res.text
    return check_project(res.json())


def options(client, p, incoming):
    res = client.get(f"/api/projects/{p['id']}/options", params={"in": incoming})
    assert res.status_code == 200, res.text
    return check_options(res.json())


def head(p):
    return next(r for r in p["revisions"] if r["id"] == p["head_id"])


def clip(p, cid):
    return next(c for c in p["clips"] if c["id"] == cid)


def approve(client, p):
    return check_project(post(client, p, "approve", status=200, revision_id=p["head_id"]).json())


def wait_job(client, p, job_id, timeout=30):
    end = time.time() + timeout
    while True:
        res = client.get(f"/api/projects/{p['id']}/jobs/{job_id}")
        assert res.status_code == 200, res.text
        job = check_job(res.json())
        if job["status"] not in ("queued", "running"):
            return job
        assert time.time() < end, f"job stuck: {job}"
        time.sleep(0.05)


def export(client, p, fmt="edl"):
    res = post(client, p, "exports", status=202, revision_id=p["head_id"], format=fmt, audience="local")
    job = check_job(res.json())
    assert (job["type"], job["revision_id"], job["project_id"]) == (fmt, p["head_id"], p["id"])
    return wait_job(client, p, job["id"])


def make_video(path, seconds=4.2):
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-f", "lavfi", "-i",
                    f"testsrc=size=320x180:rate=30:duration={seconds}", "-pix_fmt", "yuv420p",
                    "-c:v", "libx264", "-preset", "ultrafast", str(path)], check=True)
    return Path(path).read_bytes()


def upload(client, p, data, filename="a.mp4", **over):
    form = {"base_version": str(p["state_version"]), "request_id": rid(), "title": "Take",
            "source_order": "1", "start_ms": "0", "local_approved": "true", **over}
    return client.post(f"/api/projects/{p['id']}/clips", data=form, files={"file": (filename, data, "video/mp4")})


def empty_project(client, **over):
    payload = {"request_id": rid(), "name": "Fest", "priorities": PRIORITIES, "fps": 30, "target_frames": 600, **over}
    res = client.post("/api/projects", json=payload)
    assert res.status_code == 201, res.text
    return check_project(res.json())


@pytest.fixture
def drafted(client, sample_pack):
    return draft(client, sample(client))


# ---------------------------------------------------------------- routes

def test_health(client):
    res = client.get("/api/health")
    assert (res.status_code, res.json()) == (200, {"ok": True})


def test_create_list_get(client):
    p = empty_project(client, name="  Padded  ", priorities=["award", "repair"])
    assert (p["name"], p["priorities"], p["state_version"]) == ("Padded", ["award", "repair"], 1)
    assert p["clips"] == p["revisions"] == []
    assert p["head_id"] is p["approved_revision_id"] is p["undo_target_id"] is None
    assert p["coverage"]["mean_q"] is None and p["coverage"]["covered"] == []
    items = client.get("/api/projects").json()
    assert set(items) == {"items"}
    for i in items["items"]:
        _keys(i, "id name state_version")
    assert {"id": p["id"], "name": "Padded", "state_version": 1} in items["items"]
    assert get(client, p) == p


def test_create_with_no_priorities(client):
    assert empty_project(client, priorities=[])["coverage"]["priority_total"] == 0


@pytest.mark.parametrize("over", [{"name": ""}, {"name": "   "}, {"name": "x" * 101}, {"priorities": ["nope"]},
                                  {"priorities": ["unknown"]}, {"fps": 25}, {"target_frames": 599},
                                  {"request_id": ""}, {"request_id": "r" * 101}])
def test_create_invalid(client, over):
    payload = {"request_id": rid(), "name": "Fest", "priorities": [], "fps": 30, "target_frames": 600, **over}
    err(client.post("/api/projects", json=payload), 422, "invalid_input")


def test_create_retry_and_reuse(client):
    payload = {"request_id": rid(), "name": "One", "priorities": [], "fps": 30, "target_frames": 600}
    a = client.post("/api/projects", json=payload)
    b = client.post("/api/projects", json=payload)
    assert a.status_code == b.status_code == 201 and a.json()["id"] == b.json()["id"]
    assert len(client.get("/api/projects").json()["items"]) == 1
    err(client.post("/api/projects", json={**payload, "name": "Two"}), 409, "request_id_reused")
    err(client.post("/api/samples", json={"request_id": payload["request_id"], "key": "fest", "mode": "reviewed"}),
        409, "request_id_reused")


def test_missing_things_are_404(client, drafted):
    pid = drafted["id"]
    for url in ("/api/projects/nope", "/api/projects/nope/provider", f"/api/projects/{pid}/jobs/nope",
                f"/api/projects/{pid}/jobs/nope/download", f"/api/projects/{pid}/clips/nope/reviews",
                f"/api/projects/{pid}/clips/C01/media/nope/proxy.mp4", "/api/nothing", f"/api/projects/{pid}/nothing"):
        err(client.get(url), 404, "not_found")
    err(client.patch("/api/projects/nope", json={"base_version": 1, "request_id": rid(), "name": "x"}), 404, "not_found")
    err(client.patch(f"/api/projects/{pid}/clips/nope", json=body(drafted, note="x")), 404, "not_found")


def test_sample_errors(client, sample_pack):
    for bad in ({"key": "other", "mode": "reviewed"}, {"key": "fest", "mode": "other"},
                {"key": "theatre", "mode": "guided"}):
        res = client.post("/api/samples", json={"request_id": rid(), **bad})
        assert res.status_code == 422, res.text
        assert res.json()["error"]["code"] in ("invalid_input", "invalid_choice")


def test_missing_pack_is_503(client):
    err(client.post("/api/samples", json={"request_id": rid(), "key": "fest", "mode": "reviewed"}),
        503, "sample_unavailable")
    assert client.get("/api/projects").json()["items"] == []


def test_samples_are_independent(client, sample_pack):
    a, b = sample(client), sample(client)
    assert a["id"] != b["id"] and len(a["clips"]) == len(b["clips"]) == 12
    assert a["head_id"] is None and a["revisions"] == [] and a["state_version"] == 1
    draft(client, a)
    assert get(client, b)["head_id"] is None


# ---------------------------------------------------------------- numbers

def test_festival_draft(client, drafted):
    p = drafted
    assert head(p)["clip_ids"] == FEST_CUT and p["priorities"] == PRIORITIES
    cov = p["coverage"]
    assert (cov["mean_q"], cov["priority_count"], cov["priority_total"]) == (94.4, 3, 4)
    assert cov["missing"] == ["repair"] and cov["covered"] == ["award", "dance", "reaction"]
    assert cov["other_missing"] == ["curtain", "packdown", "welcome"]
    assert cov["candidates"] == {"repair": ["C01"], "welcome": ["C04"], "curtain": ["C11"], "packdown": ["C12"]}
    assert "C02" in cov["other_angle_ids"]
    assert sum(clip(p, c)["q"] for c in FEST_CUT) == 472
    assert head(p)["action"]["type"] == "draft" and head(p)["parent_id"] is None
    assert p["undo_target_id"] is None


def test_festival_swap_table(client, drafted):
    o = options(client, drafted, "C01")
    assert (o["head_id"], o["state_version"], o["incoming"]) == (drafted["head_id"], drafted["state_version"], "C01")
    got = [(x["outgoing"], x["lost"], x["priority_count"], x["mean_q"], x["clip_ids"]) for x in o["options"]]
    assert got == [
        ("C06", [], 4, 86.4, A_CUT),
        ("C05", [], 4, 85.6, ["C01", "C03", "C06", "C08", "C10"]),
        ("C03", ["entry"], 4, 87.6, ["C01", "C05", "C06", "C08", "C10"]),
        ("C10", ["award"], 3, 87.2, ["C01", "C03", "C05", "C06", "C08"]),
        ("C08", ["reaction"], 3, 86.8, B_CUT),
    ]
    assert all(x["gained"] == ["repair"] and x["incoming"] == "C01" for x in o["options"])
    assert o["options"] == EXPECTED["fest"]["options"]


@pytest.mark.parametrize("out,cut,mean,count", [("C06", A_CUT, 86.4, 4), ("C08", B_CUT, 86.8, 3)])
def test_apply_a_and_b(client, drafted, out, cut, mean, count):
    p = rev(client, drafted, "swap", incoming="C01", outgoing=out)
    assert head(p)["clip_ids"] == cut
    assert (p["coverage"]["mean_q"], p["coverage"]["priority_count"]) == (mean, count)
    assert p["state_version"] == drafted["state_version"] + 1
    a = head(p)["action"]
    assert (a["type"], a["in"], a["out"]) == ("swap", "C01", out)
    assert head(p)["parent_id"] == drafted["head_id"] == p["undo_target_id"]


def test_theatre(client, sample_pack):
    p = draft(client, sample(client, "theatre"))
    assert head(p)["clip_ids"] == ["T01", "T03", "T05", "T06", "T08"]
    assert set(p["priorities"]) == {"welcome", "dance", "reaction", "curtain"}
    assert p["coverage"]["missing"] == ["curtain"] and p["coverage"]["mean_q"] == 94.4
    assert options(client, p, "T09")["options"] == EXPECTED["theatre"]["options"]


def test_guided(client, sample_pack):
    p = sample(client, mode="guided")
    c = clip(p, "C01")
    assert c["title"] == "Projector setup" and c["eligible"] is False
    assert c["review"]["status"] != "confirmed" and c["review"]["confirmed_tags"] == []
    pr = c["review"]["proposal"]
    assert pr["suggestion"] == "unknown" and pr["source"] == "saved"
    assert pr["observation"] == "Two people adjust a cable on a projector."
    assert c["review"]["organiser_note"] == "They restored the signal before doors opened."
    p = draft(client, p)
    assert head(p)["clip_ids"] == FEST_CUT and "C01" in p["coverage"]["unresolved_ids"]
    assert p["coverage"]["candidates"].get("repair") == []
    res = client.get(f"/api/projects/{p['id']}/options", params={"in": "C01"})
    err(res, 422, "invalid_choice")
    p2 = patch(client, p, "C01", review={"status": "confirmed", "confirmed_tags": ["repair"],
                                         "basis": "Organiser confirmed", "organiser_note": c["review"]["organiser_note"]})
    assert p2["coverage"]["candidates"]["repair"] == ["C01"]
    assert clip(p2, "C01")["review"]["proposal"] == pr, "human review must not touch the proposal"
    items = client.get(f"/api/projects/{p['id']}/clips/C01/reviews").json()
    assert set(items) == {"items"} and len(items["items"]) >= 2
    for i in items["items"]:
        _keys(i, "at review")
        check_review(i["review"])
    assert [i["at"] for i in items["items"]] == sorted(i["at"] for i in items["items"])
    assert items["items"][-1]["review"]["confirmed_tags"] == ["repair"]


def test_lock_c06_then_lock_all(client, drafted):
    p = rev(client, drafted, "lock", clip_id="C06")
    assert head(p)["locks"] == ["C06"] and head(p)["action"]["clip_id"] == "C06"
    o = options(client, p, "C01")["options"]
    assert o[0]["outgoing"] == "C05" and "C06" not in [x["outgoing"] for x in o]
    for c in ("C03", "C05", "C08", "C10"):
        p = rev(client, p, "lock", clip_id=c)
    assert head(p)["locks"] == FEST_CUT and options(client, p, "C01")["options"] == []
    p = rev(client, p, "unlock", clip_id="C10")
    assert [x["outgoing"] for x in options(client, p, "C01")["options"]] == ["C10"]
    p2 = draft(client, p, head(p)["locks"])
    assert set(head(p2)["locks"]) <= set(head(p2)["clip_ids"]) and head(p2)["locks"] == head(p)["locks"]


def test_undo_walks_back(client, drafted):
    r1 = head(drafted)
    p = rev(client, drafted, "swap", incoming="C01", outgoing="C06")
    r2 = head(p)
    p = rev(client, p, "lock", clip_id="C08")
    r3 = head(p)
    p = rev(client, p, "undo")
    assert (head(p)["clip_ids"], head(p)["locks"]) == (r2["clip_ids"], [])
    assert head(p)["action"]["restored_id"] == r2["id"] and head(p)["parent_id"] == r3["id"]
    assert p["undo_target_id"] == r1["id"]
    p = rev(client, p, "undo")
    assert head(p)["clip_ids"] == r1["clip_ids"] and head(p)["action"]["restored_id"] == r1["id"]
    assert p["undo_target_id"] is None and len(p["revisions"]) == 5
    res = client.post(f"/api/projects/{p['id']}/revisions", json=body(p, operation="undo"))
    err(res, 422, "invalid_choice")
    assert get(client, p)["state_version"] == p["state_version"]


# ---------------------------------------------------------------- errors on decision routes

@pytest.mark.parametrize("payload", [
    {"operation": "swap", "incoming": "C05", "outgoing": "C06"},
    {"operation": "swap", "incoming": "C01", "outgoing": "C02"},
    {"operation": "lock", "clip_id": "C01"},
    {"operation": "unlock", "clip_id": "C05"},
    {"operation": "undo"},
])
def test_revision_invalid_choice(client, drafted, payload):
    res = client.post(f"/api/projects/{drafted['id']}/revisions", json=body(drafted, **payload))
    err(res, 422, "invalid_choice")
    assert get(client, drafted) == drafted


@pytest.mark.parametrize("payload", [{}, {"operation": "explode"}, {"operation": "swap", "incoming": "C01"},
                                     {"operation": "lock"}])
def test_revision_invalid_input(client, drafted, payload):
    res = client.post(f"/api/projects/{drafted['id']}/revisions", json=body(drafted, **payload))
    err(res, 422, "invalid_input")


def test_locked_clip_cannot_be_swapped_out(client, drafted):
    p = rev(client, drafted, "lock", clip_id="C06")
    res = client.post(f"/api/projects/{p['id']}/revisions",
                      json=body(p, operation="swap", incoming="C01", outgoing="C06"))
    err(res, 422, "invalid_choice")


def test_draft_and_options_errors(client, drafted):
    p = empty_project(client)
    err(client.post(f"/api/projects/{p['id']}/draft", json=body(p, locked_ids=[])), 422, "insufficient_clips")
    err(client.post(f"/api/projects/{drafted['id']}/draft", json=body(drafted, locked_ids=["C05"])), 422,
        "invalid_choice")
    url = f"/api/projects/{drafted['id']}/options"
    err(client.get(url, params={"in": "C05"}), 422, "invalid_choice")
    res = client.get(url, params={"in": "nope"})
    assert res.status_code in (404, 422), res.text
    err(client.get(url), 422, "invalid_input")


def test_approve_and_export_errors(client, drafted):
    url = f"/api/projects/{drafted['id']}"
    good = {"revision_id": drafted["head_id"], "format": "edl", "audience": "local"}
    err(client.post(f"{url}/exports", json=body(drafted, **good)), 409, "not_approved")
    res = client.post(f"{url}/approve", json=body(drafted, revision_id="nope"))
    assert res.status_code in (404, 409, 422), res.text
    old = drafted["head_id"]
    p = rev(client, drafted, "lock", clip_id="C06")
    res = client.post(f"{url}/approve", json=body(p, revision_id=old))
    assert res.status_code in (409, 422), res.text
    p = approve(client, p)
    assert p["approved_revision_id"] == p["head_id"]
    for bad in ({"format": "avi"}, {"audience": "world"}):
        err(client.post(f"{url}/exports", json=body(p, **{**good, "revision_id": p["head_id"], **bad})), 422,
            "invalid_input")
    res = client.post(f"{url}/exports", json=body(p, **{**good, "revision_id": p["head_id"], "audience": "public"}))
    err(res, 403, "rights_blocked")


def test_edl_export(client, drafted, runtime):
    p = rev(client, drafted, "swap", incoming="C01", outgoing="C06")
    p = approve(client, p)
    version = p["state_version"]
    job = export(client, p)
    assert job["status"] == "done", job
    assert get(client, p)["state_version"] == version, "export must not bump the version"
    assert get(client, p)["approved_revision_id"] == p["head_id"]
    res = client.get(job["output_url"])
    assert res.status_code == 200, res.text
    assert "attachment" in res.headers.get("content-disposition", "")
    edl = res.json()
    for k in ("project_id", "revision", "parent", "fps", "target_frames", "clip_ids", "locks", "media_versions",
              "action", "shots"):
        assert k in edl, k
    assert edl["clip_ids"] == A_CUT and [s["id"] for s in edl["shots"]] == A_CUT
    for s in edl["shots"]:
        _keys(s, "id first_frame frame_count")
        assert s["frame_count"] == 120
    assert (edl["action"]["in"], edl["action"]["out"]) == ("C01", "C06")
    assert edl["media_versions"] == head(p)["media_versions"]
    text = res.text
    assert str(runtime) not in text and runtime.name not in text and "organiser" not in text


# ---------------------------------------------------------------- invalidation and preview

REVIEW = {"status": "confirmed", "confirmed_tags": ["entry", "welcome"], "basis": "b", "organiser_note": "n"}
CHANGES = {
    "review": lambda c, p: patch(c, p, "C02", review=REVIEW),
    "ratings": lambda c, p: patch(c, p, "C02", ratings={"clarity": 1, "stability": 1, "framing": 1}),
    "rights": lambda c, p: patch(c, p, "C02", rights={"local": True, "external": True, "public": False}),
    "source_order": lambda c, p: patch(c, p, "C02", source_order=40),
    "priorities": lambda c, p: patch(c, p, priorities=["dance"]),
    "draft": lambda c, p: draft(c, p),
    "swap": lambda c, p: rev(c, p, "swap", incoming="C01", outgoing="C06"),
    "lock": lambda c, p: rev(c, p, "lock", clip_id="C06"),
}


@pytest.mark.parametrize("kind", CHANGES)
def test_change_clears_approval(client, drafted, kind):
    p = approve(client, drafted)
    assert p["state_version"] == drafted["state_version"] + 1
    after = CHANGES[kind](client, p)
    assert after["approved_revision_id"] is None
    assert after["state_version"] == p["state_version"] + 1
    if kind not in ("draft", "swap", "lock"):
        assert after["head_id"] == p["head_id"], "metadata change must not redraft"
        assert head(after)["clip_ids"] == FEST_CUT


@pytest.mark.parametrize("kind", ["unlock", "undo"])
def test_unlock_and_undo_clear_approval(client, drafted, kind):
    p = approve(client, rev(client, drafted, "lock", clip_id="C06"))
    after = rev(client, p, kind, **({"clip_id": "C06"} if kind == "unlock" else {}))
    assert after["approved_revision_id"] is None


def test_note_and_rename_keep_approval(client, drafted):
    p = approve(client, drafted)
    a = patch(client, p, "C01", note="keep this")
    b = patch(client, a, name="Renamed")
    assert (b["approved_revision_id"], b["state_version"]) == (p["head_id"], p["state_version"])
    assert clip(b, "C01")["note"] == "keep this" and b["name"] == "Renamed"


def test_patch_errors(client, drafted):
    url = f"/api/projects/{drafted['id']}"
    for target in (url, f"{url}/clips/C01"):
        err(client.patch(target, json=body(drafted)), 422, "invalid_input")
    stale = {**body(drafted, note="x"), "base_version": drafted["state_version"] + 7}
    assert err(client.patch(f"{url}/clips/C01", json=stale), 409, "stale_version")["current_version"] == drafted["state_version"]
    for bad in ({"note": "n" * 501}, {"ratings": {"clarity": 6, "stability": 1, "framing": 1}},
                {"ratings": {"clarity": 1}}, {"rights": {"local": True}}, {"source_order": 0},
                {"source_order": -1}, {"review": {"status": "confirmed"}},
                {"review": {**REVIEW, "confirmed_tags": []}}, {"review": {**REVIEW, "confirmed_tags": ["unknown"]}},
                {"review": {**REVIEW, "basis": "b" * 501}}, {"review": {**REVIEW, "proposal": None}}, {"q": 100}):
        res = client.patch(f"{url}/clips/C01", json=body(drafted, **bad))
        assert res.status_code == 422, f"{bad} -> {res.status_code} {res.text[:200]}"
    assert get(client, drafted) == drafted


def test_preview_changes_nothing(client, drafted):
    p = approve(client, drafted)
    before = get(client, p)
    options(client, p, "C01")
    options(client, p, "C02")
    assert get(client, p) == before


# ---------------------------------------------------------------- idempotency and concurrency

def test_retry_has_no_second_effect(client, drafted):
    url = f"/api/projects/{drafted['id']}/revisions"
    payload = body(drafted, operation="swap", incoming="C01", outgoing="C06")
    a = client.post(url, json=payload)
    b = client.post(url, json=payload)
    assert a.status_code == b.status_code == 201
    assert a.json()["head_id"] == b.json()["head_id"]
    p = get(client, drafted)
    assert len(p["revisions"]) == 2 and p["state_version"] == drafted["state_version"] + 1
    err(client.post(url, json={**payload, "outgoing": "C08"}), 409, "request_id_reused")
    err(client.post(f"/api/projects/{p['id']}/draft",
                    json={**body(p, locked_ids=[]), "request_id": payload["request_id"]}), 409, "request_id_reused")


def test_request_ids_scoped_per_project(client, sample_pack):
    a, b = sample(client), sample(client)
    for p in (a, b):
        res = client.post(f"/api/projects/{p['id']}/draft",
                          json={"base_version": 1, "request_id": "same-id", "locked_ids": []})
        assert res.status_code == 201 and res.json()["id"] == p["id"]


def test_stale_version(client, drafted):
    rev(client, drafted, "lock", clip_id="C06")
    res = client.post(f"/api/projects/{drafted['id']}/revisions",
                      json=body(drafted, operation="swap", incoming="C01", outgoing="C08"))
    assert err(res, 409, "stale_version")["current_version"] == drafted["state_version"] + 1


def test_two_threads_one_revision(client, drafted):
    url = f"/api/projects/{drafted['id']}/revisions"
    for _ in range(3):
        p = get(client, drafted)
        payloads = [body(p, operation="lock", clip_id=c) for c in head(p)["clip_ids"] if c not in head(p)["locks"]][:2]
        gate, out = threading.Barrier(2), []

        def go(payload):
            gate.wait()
            out.append(client.post(url, json=payload))

        threads = [threading.Thread(target=go, args=(x,)) for x in payloads]
        [t.start() for t in threads]
        [t.join(20) for t in threads]
        assert sorted(r.status_code for r in out) == [201, 409], [r.text[:200] for r in out]
        assert len(get(client, p)["revisions"]) == len(p["revisions"]) + 1


def test_restart_keeps_everything(client, drafted):
    p = rev(client, drafted, "swap", incoming="C01", outgoing="C06")
    p = patch(client, p, "C01", note="survives")
    p = approve(client, rev(client, p, "lock", clip_id="C08"))
    payload = body(p, operation="unlock", clip_id="C08")
    url = f"/api/projects/{p['id']}/revisions"
    assert client.post(url, json=payload).status_code == 201
    before = get(client, p)
    from api.main import app
    with TestClient(app, base_url=BASE) as again:
        assert get(again, p) == before
        assert again.post(url, json=payload).status_code == 201
        assert get(again, p) == before
        undone = rev(again, before, "undo")
        assert head(undone)["locks"] == ["C08"]


# ---------------------------------------------------------------- provider, analysis, upload

def test_provider_and_analysis_offline(client, drafted, monkeypatch):
    for k in ("GEMINI_API_KEY", "GEMINI_MODEL"):
        monkeypatch.delenv(k, raising=False)
    url = f"/api/projects/{drafted['id']}"
    res = client.get(f"{url}/provider")
    assert (res.status_code, res.json()) == (200, {"available": False, "provider": "gemini", "model_id": None})
    c = clip(drafted, "C01")
    req = {"provider": "gemini", "model_id": "m", "media_version": c["media_version"],
           "evidence_ms": [500, 2000, 3500], "consent": True}
    res = client.post(f"{url}/clips/C01/analysis", json=body(drafted, **req))
    assert res.status_code in (403, 503), res.text  # precedence of the two refusals is not specified
    p = patch(client, drafted, "C01", rights={"local": True, "external": True, "public": False})
    err(client.post(f"{url}/clips/C01/analysis", json=body(p, **req)), 503, "provider_unavailable")
    for bad in ({"consent": False}, {"evidence_ms": [500]}, {"provider": "other"}, {"media_version": "0" * 16}):
        res = client.post(f"{url}/clips/C01/analysis", json=body(p, **{**req, **bad}))
        assert 400 <= res.status_code < 504 and res.status_code != 500, f"{bad}: {res.status_code} {res.text}"
    assert get(client, p) == p


def test_analysis_needs_external_permission(client, drafted, monkeypatch):
    from api import vision
    sent = []
    monkeypatch.setenv("GEMINI_API_KEY", "test-only-not-a-key")
    monkeypatch.setenv("GEMINI_MODEL", "m")
    monkeypatch.setattr(vision, "suggest", lambda *a, **k: sent.append(a))  # no network
    c = clip(drafted, "C01")
    res = client.post(f"/api/projects/{drafted['id']}/clips/C01/analysis", json=body(
        drafted, provider="gemini", model_id="m", media_version=c["media_version"],
        evidence_ms=[500, 2000, 3500], consent=True))
    err(res, 403, "rights_blocked")
    assert sent == []


def test_upload_real_video(client, tmp_path):
    p = empty_project(client)
    res = upload(client, p, make_video(tmp_path / "v.mp4"), title="Take one")
    assert res.status_code == 202, res.text
    job = check_job(res.json())
    assert job["type"] == "media" and job["clip_id"] and job["project_id"] == p["id"]
    job = wait_job(client, p, job["id"], 60)
    assert job["status"] == "done", job
    p2 = get(client, p)
    c = clip(p2, job["clip_id"])
    assert (c["status"], c["frame_count"], c["ratings"], c["title"]) == ("ready", 120, None, "Take one")
    assert c["review"]["status"] == "pending" and c["eligible"] is False and c["media_kind"] == "recording"
    assert c["rights"] == {"local": True, "external": False, "public": False}
    assert p2["state_version"] > p["state_version"]
    assert [f["ms"] for f in c["frames"]] == [500, 2000, 3500]
    for u in [c["proxy_url"], c["thumbnail_url"], *[f["url"] for f in c["frames"]]]:
        assert client.get(u).status_code == 200, u


def test_upload_errors(client, tmp_path):
    p = empty_project(client)
    data = make_video(tmp_path / "v.mp4")
    for over in ({"title": ""}, {"title": "x" * 101}, {"source_order": "0"}, {"start_ms": "-1"}):
        err(upload(client, p, data, **over), 422, "invalid_input")
    res = upload(client, p, data, local_approved="false")
    assert res.status_code in (403, 422), res.text
    err(upload(client, p, data, base_version="99"), 409, "stale_version")
    assert get(client, p)["clips"] == []


@pytest.mark.parametrize("kind", ["corrupt", "short"])
def test_upload_bad_media(client, tmp_path, runtime, kind):
    p = empty_project(client)
    data = b"not a video at all" * 100 if kind == "corrupt" else make_video(tmp_path / "s.mp4", 2)
    res = upload(client, p, data)
    if res.status_code == 202:
        job = wait_job(client, p, res.json()["id"], 60)
        assert job["status"] == "failed" and job["error_code"], job
        c = clip(get(client, p), job["clip_id"])
        assert c["status"] == "failed" and c["eligible"] is False and c["reason"]
        assert runtime.name not in json.dumps([job, c]) and "\\" not in job["message"] + c["reason"]
    else:
        err(res, 415, "unsupported_media")


def test_upload_retry(client, tmp_path, runtime):
    p = empty_project(client)
    data = make_video(tmp_path / "v.mp4")
    args = {"request_id": "up-1", "base_version": "1"}
    a = upload(client, p, data, **args)
    wait_job(client, p, a.json()["id"], 60)
    b = upload(client, p, data, **args)
    assert a.status_code == b.status_code == 202 and a.json()["id"] == b.json()["id"]
    assert b.json()["clip_id"] == a.json()["clip_id"] and len(get(client, p)["clips"]) == 1
    err(upload(client, p, data + b"\0", **args), 409, "request_id_reused")
    err(upload(client, p, data, title="Other", **args), 409, "request_id_reused")
    assert len(get(client, p)["clips"]) == 1
    assert len([f for f in (runtime / "originals").rglob("*") if f.is_file()]) == 1


def test_five_real_imports_to_mp4_then_withdraw_mid_render(client, tmp_path, runtime):
    p = empty_project(client)
    for i in range(1, 6):
        # a different length gives each upload different bytes
        res = upload(client, p, make_video(tmp_path / f"{i}.mp4", 4.1 + i / 10), title=f"Take {i}", source_order=str(i))
        job = wait_job(client, p, check_job(res.json())["id"], 60)
        assert job["status"] == "done", job
        p = get(client, p)
        if i == 5:
            res = client.post(f"/api/projects/{p['id']}/draft", json=body(p, locked_ids=[]))
            assert "4" in err(res, 422, "insufficient_clips")["message"]
        p = patch(client, p, job["clip_id"], ratings={"clarity": 3, "stability": 3, "framing": 3},
                  review={"status": "confirmed", "confirmed_tags": ["dance"], "basis": "", "organiser_note": ""})
    p = approve(client, draft(client, p))
    job = export(client, p, "mp4")
    assert job["status"] == "done", job
    res = client.get(job["output_url"])
    assert res.status_code == 200 and res.headers["content-type"] == "video/mp4"
    out = tmp_path / "out.mp4"
    out.write_bytes(res.content)
    probe = json.loads(subprocess.run(
        ["ffprobe", "-v", "error", "-count_frames", "-show_entries",
         "stream=codec_type,width,height,avg_frame_rate,nb_read_frames", "-of", "json", str(out)],
        capture_output=True, check=True).stdout)["streams"]
    assert probe == [{"codec_type": "video", "width": 1280, "height": 720, "avg_frame_rate": "30/1",
                      "nb_read_frames": "600"}]

    second = post(client, p, "exports", status=202, revision_id=p["head_id"], format="mp4", audience="local").json()
    victim = head(p)["clip_ids"][-1]
    p = patch(client, p, victim, rights={"local": False, "external": False, "public": False})
    for job_id in (job["id"], second["id"]):
        after = wait_job(client, p, job_id, 60)
        assert after["output_url"] is None and after["status"] == "cancelled", after
        err(client.get(f"/api/projects/{p['id']}/jobs/{job_id}/download"), 403, "rights_blocked")
    for folder in ("media", "originals"):
        assert not [f for f in (runtime / folder / p["id"] / victim).rglob("*") if f.is_file()], folder
    assert not [f for f in (runtime / "exports").rglob("*") if f.is_file()], "exports that used the shot remain"
