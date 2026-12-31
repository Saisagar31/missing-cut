"""Hostile tests from outside: hosts, origins, ids, types, leaks and withdrawal."""
import json
from pathlib import Path

import pytest

from test_contract import (approve, body, check_job, clip, draft, empty_project, err, export, get, head, make_video,
                           patch, post, rev, rid, sample, upload, wait_job)

REPO = Path(__file__).resolve().parents[1]
CANARY = "ZZCANARY7"
WITHDRAWN = {"local": False, "external": False, "public": False}


def clean(res, runtime):
    """No error body may leak a path, a traceback or the submitted canary."""
    assert res.status_code < 500 or res.status_code == 503, f"{res.status_code} {res.text[:300]}"
    low = res.text.replace("\\\\", "\\").replace("\\", "/").lower()
    for needle in (str(runtime), str(REPO), "C:/Users", "/site-packages", "Traceback", 'File "', CANARY, "sqlite3."):
        assert needle.replace("\\", "/").lower() not in low, f"leak {needle!r}: {res.text[:300]}"
    assert res.headers.get("access-control-allow-origin") != "*"
    return res


def refused(res, runtime, *statuses):
    clean(res, runtime)
    assert res.status_code in (statuses or (400, 404, 405, 409, 415, 422)), f"{res.status_code} {res.text[:300]}"
    assert set(res.json()) == {"error"} and set(res.json()["error"]) >= {"code", "message"}, res.text
    return res


@pytest.fixture
def drafted(client, sample_pack):
    return draft(client, sample(client))


def creation(**over):
    return {"request_id": rid(), "name": "Fest", "priorities": [], "fps": 30, "target_frames": 600, **over}


# ---------------------------------------------------------------- host and origin

@pytest.mark.parametrize("host", ["evil.example", "127.0.0.1.evil.example", "localhost.evil.example",
                                  "evil.example:8000", "192.168.1.5:8000", "127.0.0.1@evil.example"])
def test_foreign_host(client, runtime, host):
    refused(client.get("/api/projects", headers={"host": host}), runtime, 400, 403, 421)
    refused(client.post("/api/projects", json=creation(), headers={"host": host}), runtime, 400, 403, 421)
    assert client.get("/api/projects").json()["items"] == []


@pytest.mark.parametrize("host", ["127.0.0.1:8000", "localhost:8000", "localhost:5173", "127.0.0.1"])
def test_loopback_hosts_work(client, host):
    assert client.get("/api/health", headers={"host": host}).status_code == 200


@pytest.mark.parametrize("origin", ["http://evil.example", "null", "http://127.0.0.1.evil.example:8000",
                                    "http://localhost:9999", "http://evil.example:5173", "file://"])
def test_foreign_origin_write(client, drafted, runtime, origin):
    h = {"origin": origin}
    url = f"/api/projects/{drafted['id']}"
    refused(client.post("/api/projects", json=creation(), headers=h), runtime, 403)
    refused(client.patch(url, json=body(drafted, name="pwned"), headers=h), runtime, 403)
    refused(client.patch(f"{url}/clips/C01", json=body(drafted, rights=WITHDRAWN), headers=h), runtime, 403)
    refused(client.post(f"{url}/draft", json=body(drafted, locked_ids=[]), headers=h), runtime, 403)
    assert get(client, drafted) == drafted
    assert len(client.get("/api/projects").json()["items"]) == 1


@pytest.mark.parametrize("origin", ["http://127.0.0.1:8000", "http://localhost:5173", "http://127.0.0.1:5173"])
def test_own_origin_write(client, origin):
    assert client.post("/api/projects", json=creation(), headers={"origin": origin}).status_code == 201


def test_no_wildcard_cors(client, drafted, runtime):
    url = f"/api/projects/{drafted['id']}"
    evil = {"origin": "http://evil.example", "access-control-request-method": "PATCH"}
    for res in (client.options(url, headers=evil), client.get(url, headers={"origin": "http://evil.example"}),
                client.get("/api/health"), client.get("/api/nope"),
                client.get(clip(drafted, "C01")["proxy_url"])):
        assert res.headers.get("access-control-allow-origin") not in ("*", "http://evil.example")


# ---------------------------------------------------------------- traversal

TRAVERSAL = ["..%2f..%2fapp.sqlite3", "%2e%2e%2f%2e%2e%2fapp.sqlite3", "..%5c..%5capp.sqlite3",
             "%252e%252e%252fapp.sqlite3", "....%2f%2f....%2f%2fapp.sqlite3", "%00", "C:%5cWindows%5cwin.ini",
             "%2fetc%2fpasswd"]


def not_served(res, runtime, api=True):
    clean(res, runtime)
    assert not res.content.startswith(b"SQLite format") and b"[fonts]" not in res.content
    if api:
        assert res.status_code in (400, 404, 405, 422), f"{res.request.url} -> {res.status_code} {res.text[:200]}"


@pytest.mark.parametrize("bad", TRAVERSAL)
def test_traversal_in_api_ids(client, drafted, runtime, bad):
    pid, c = drafted["id"], clip(drafted, "C01")
    v = c["media_version"]
    for url in (f"/api/projects/{bad}", f"/api/projects/{pid}/clips/{bad}/reviews",
                f"/api/projects/{pid}/clips/{bad}/media/{v}/proxy.mp4",
                f"/api/projects/{pid}/clips/C01/media/{bad}/proxy.mp4",
                f"/api/projects/{pid}/clips/C01/media/{v}/{bad}",
                f"/api/projects/{bad}/clips/C01/media/{v}/proxy.mp4",
                f"/api/projects/{pid}/jobs/{bad}", f"/api/projects/{pid}/jobs/{bad}/download",
                f"/api/practice/{bad}"):
        not_served(client.get(url), runtime)


@pytest.mark.parametrize("bad", TRAVERSAL)
def test_traversal_in_static(client, drafted, runtime, bad):
    for url in (f"/demo/{bad}", f"/{bad}", f"/assets/{bad}"):
        not_served(client.get(url), runtime, api=False)


def test_asset_allowlist(client, drafted, runtime):
    c = clip(drafted, "C01")
    base = c["proxy_url"].split("?")[0].rsplit("/", 1)[0]
    d = runtime / "media" / drafted["id"] / "C01" / c["media_version"]
    if d.is_dir():
        (d / "secret.txt").write_text("SECRET")
    for asset in ("secret.txt", "proxy.mp4%00.jpg", "PROXY.MP4.bak", "proxy.mp4%20", "..", ""):
        res = client.get(f"{base}/{asset}")
        assert res.status_code != 200 or b"SECRET" not in res.content and res.headers["content-type"].startswith("text/html")


def test_upload_filename_is_ignored(client, runtime, tmp_path):
    p = empty_project(client)
    data = make_video(tmp_path / "v.mp4")
    res = upload(client, p, data, filename="../../../../evil_marker.mp4")
    assert res.status_code == 202, res.text
    wait_job(client, p, res.json()["id"], 60)
    assert not list(runtime.parent.rglob("evil_marker*")) and not list(REPO.glob("**/evil_marker*"))


# ---------------------------------------------------------------- cross project

def test_other_projects_ids(client, drafted, runtime):
    other = draft(client, sample(client, "theatre"))
    for c in ("T01", "T02", "T03"):
        other = rev(client, other, "lock", clip_id=c) if c in head(other)["clip_ids"] else other
    other = approve(client, other)
    job = export(client, other)
    a, t = f"/api/projects/{drafted['id']}", clip(other, "T01")
    for url in (f"{a}/clips/T01/reviews", f"{a}/clips/T01/media/{t['media_version']}/proxy.mp4",
                f"{a}/jobs/{job['id']}", f"{a}/jobs/{job['id']}/download"):
        refused(client.get(url), runtime, 404)
    refused(client.patch(f"{a}/clips/T01", json=body(drafted, note="x")), runtime, 404)
    foreign = other["head_id"]
    if foreign not in [r["id"] for r in drafted["revisions"]]:
        refused(client.post(f"{a}/approve", json=body(drafted, revision_id=foreign)), runtime, 404, 409, 422)
        refused(client.post(f"{a}/exports", json=body(drafted, revision_id=foreign, format="edl", audience="local")),
                runtime, 404, 409, 422)
    refused(client.post(f"{a}/revisions", json=body(drafted, operation="swap", incoming="T09", outgoing="C06")),
            runtime, 404, 422)
    refused(client.get(f"{a}/options", params={"in": "T09"}), runtime, 404, 422)
    assert get(client, drafted) == drafted


# ---------------------------------------------------------------- types and sizes

@pytest.mark.parametrize("over", [{"fps": True}, {"target_frames": True}, {"fps": "30"}, {"fps": 30.5},
                                  {"name": 5}, {"priorities": "repair"}, {"request_id": 7}, {"name": None},
                                  {"priorities": ["dance", "dance"]}, {"target_frames": 10**40}])
def test_bad_types_on_create(client, runtime, over):
    refused(client.post("/api/projects", json=creation(**over)), runtime, 422)


CLIP_BAD = [{"base_version": True, "note": "x"}, {"base_version": "1", "note": "x"}, {"base_version": 1.0, "note": "x"},
            {"source_order": True}, {"source_order": "3"}, {"source_order": 2.5}, {"source_order": 2**63},
            {"source_order": 10**40}, {"ratings": {"clarity": True, "stability": 1, "framing": 1}},
            {"ratings": {"clarity": "5", "stability": 1, "framing": 1}},
            {"ratings": {"clarity": 10**40, "stability": 1, "framing": 1}},
            {"rights": {"local": 1, "external": 0, "public": 0}},
            {"rights": {"local": "true", "external": False, "public": False}}, {"note": 5}, {"note": None}]


@pytest.mark.parametrize("bad", CLIP_BAD)
def test_bad_types_on_clip_patch(client, drafted, runtime, bad):
    # base_version True == 1, which is the real version here before drafting
    p = sample(client)
    res = client.patch(f"/api/projects/{p['id']}/clips/C01", json={**body(p), **bad})
    refused(res, runtime, 422)
    assert get(client, p) == p


@pytest.mark.parametrize("version", [True, 10**40, 2**63, -1, "1", None])
def test_bad_base_version(client, sample_pack, runtime, version):
    p = sample(client)
    res = client.post(f"/api/projects/{p['id']}/draft",
                      json={"base_version": version, "request_id": rid(), "locked_ids": []})
    refused(res, runtime, 409, 422)
    assert get(client, p)["head_id"] is None


def test_unknown_fields(client, drafted, runtime):
    a = f"/api/projects/{drafted['id']}"
    extra = {CANARY: CANARY}
    calls = [
        client.post("/api/projects", json=creation(**extra)),
        client.post("/api/samples", json={"request_id": rid(), "key": "fest", "mode": "reviewed", **extra}),
        client.patch(a, json=body(drafted, name="n", **extra)),
        client.patch(a, json=body(drafted, state_version=99)),
        client.patch(f"{a}/clips/C01", json=body(drafted, note="n", **extra)),
        client.patch(f"{a}/clips/C01", json=body(drafted, title="t")),
        client.patch(f"{a}/clips/C01", json=body(drafted, rights={**WITHDRAWN, **extra})),
        client.patch(f"{a}/clips/C01", json=body(drafted, ratings={"clarity": 1, "stability": 1, "framing": 1, **extra})),
        client.post(f"{a}/draft", json=body(drafted, locked_ids=[], **extra)),
        client.post(f"{a}/revisions", json=body(drafted, operation="lock", clip_id="C06", **extra)),
        client.post(f"{a}/approve", json=body(drafted, revision_id=drafted["head_id"], **extra)),
        client.post(f"{a}/exports", json=body(drafted, revision_id=drafted["head_id"], format="edl",
                                              audience="local", **extra)),
        client.post(f"{a}/clips/C01/analysis", json=body(drafted, provider="gemini", model_id="m", media_version="x",
                                                         evidence_ms=[500, 2000, 3500], consent=True, **extra)),
    ]
    for res in calls:
        refused(res, runtime, 422)
    assert get(client, drafted) == drafted


def test_upload_unknown_field(client, runtime, tmp_path):
    p = empty_project(client)
    refused(upload(client, p, b"x" * 100, rights_public="true"), runtime, 422)


@pytest.mark.parametrize("name", ["x" * 101, "x" * 100000], ids=["101", "100k"])
def test_long_names(client, drafted, runtime, name):
    refused(client.post("/api/projects", json=creation(name=name)), runtime, 413, 422)
    refused(client.patch(f"/api/projects/{drafted['id']}", json=body(drafted, name=name)), runtime, 413, 422)


def test_exactly_100_is_fine(client):
    assert empty_project(client, name="x" * 100)["name"] == "x" * 100


@pytest.mark.parametrize("name", ["a\x00b", "a\r\nSet-Cookie: x", "a\x1b[31m", "a\u202eb"])
def test_control_characters(client, runtime, name):
    res = clean(client.post("/api/projects", json=creation(name=name)), runtime)
    assert res.status_code in (201, 422), res.text
    assert client.get("/api/projects").status_code == 200


@pytest.mark.parametrize("raw", [
    b'{"request_id":"a","name":"\\ud800","priorities":[],"fps":30,"target_frames":600}',
    b'{"request_id":"\\udfff","name":"n","priorities":[],"fps":30,"target_frames":600}',
    b'{"request_id":"b","name":"n","priorities":[],"fps":NaN,"target_frames":600}',
    b'{"request_id":"c","name":"n","priorities":[],"fps":30,"target_frames":1e999}',
    b'{"request_id":"d","name":"n","priorities":' + b"[" * 100000 + b"]" * 100000 + b',"fps":30,"target_frames":600}',
    b'{"request_id":"e","name":"n","priorities":[],"fps":30,"target_frames":' + b"9" * 6000 + b'}',
    b"{" + CANARY.encode(), b"[]", b"null", b'"' + CANARY.encode() + b'"', b"", b"\xff\xfe\x00"],
    ids=["surrogate-name", "surrogate-id", "nan", "inf", "deep", "bigint", "broken", "list", "null", "string",
         "empty", "binary"])
def test_hostile_json(client, runtime, raw):
    res = client.post("/api/projects", content=raw, headers={"content-type": "application/json"})
    refused(res, runtime, 400, 413, 422)
    assert client.get("/api/projects").json()["items"] == []


@pytest.mark.parametrize("ctype", ["text/plain", "application/x-www-form-urlencoded", "multipart/form-data", None])
def test_wrong_content_type(client, runtime, ctype):
    headers = {"content-type": ctype} if ctype else {}
    res = client.post("/api/projects", content=json.dumps(creation()), headers=headers)
    refused(res, runtime, 400, 415, 422)
    assert client.get("/api/projects").json()["items"] == []


@pytest.mark.parametrize("name", ["'; DROP TABLE projects;--", '" OR "1"="1', "%' _\\", "Robert'); --"])
def test_sql_metacharacters(client, drafted, name):
    p = empty_project(client, name=name)
    assert get(client, p)["name"] == name
    q = patch(client, drafted, "C01", note=name)
    assert clip(q, "C01")["note"] == name
    assert len(client.get("/api/projects").json()["items"]) == 2


@pytest.mark.parametrize("bad", ["' OR 1=1--", "p1' --", "1;DROP TABLE clips"])
def test_sql_in_ids(client, drafted, runtime, bad):
    a = f"/api/projects/{drafted['id']}"
    refused(client.get(f"/api/projects/{bad}"), runtime, 404)
    refused(client.get(f"{a}/jobs/{bad}"), runtime, 404)
    refused(client.get(f"{a}/clips/{bad}/reviews"), runtime, 404)
    refused(client.get(f"{a}/options", params={"in": bad}), runtime, 404, 422)


def test_errors_do_not_echo(client, drafted, runtime):
    a = f"/api/projects/{drafted['id']}"
    for res in (
        client.get(f"/api/projects/{CANARY}"), client.get(f"/api/{CANARY}"), client.get(f"{a}/clips/{CANARY}/reviews"),
        client.get(f"{a}/options", params={"in": CANARY}), client.get(f"{a}/jobs/{CANARY}"),
        client.post("/api/projects", json=creation(priorities=[CANARY])),
        client.post("/api/samples", json={"request_id": rid(), "key": CANARY, "mode": "reviewed"}),
        client.post(f"{a}/draft", json=body(drafted, locked_ids=[CANARY])),
        client.post(f"{a}/revisions", json=body(drafted, operation=CANARY)),
        client.post(f"{a}/revisions", json=body(drafted, operation="swap", incoming=CANARY, outgoing=CANARY)),
        client.post(f"{a}/approve", json=body(drafted, revision_id=CANARY)),
        client.patch(f"{a}/clips/C01", json=body(drafted, source_order=CANARY)),
        client.post(f"{a}/clips", data={"title": CANARY}),
        client.request("DELETE", f"{a}/clips/{CANARY}"),
    ):
        refused(res, runtime)


FORM = ('--B\r\nContent-Disposition: form-data; name="title"\r\n\r\nx\r\n--B--\r\n').encode()


@pytest.mark.parametrize("ctype,raw", [
    ("multipart/form-data", FORM), ("multipart/form-data; boundary=", FORM),
    ("multipart/form-data; boundary=B; charset=bogus", FORM),
    ("multipart/form-data; boundary=B", b"--B\r\ngarbage"),
    ("multipart/form-data; boundary=B", b'--B\r\nContent-Disposition: form-data\r\n\r\nx\r\n--B--\r\n'),
    ("multipart/form-data; boundary=B", FORM.replace(b"\r\nx\r\n", b"\r\n" + b"x" * 10000 + b"\r\n")),
], ids=["no-boundary", "empty-boundary", "bad-charset", "truncated", "no-name", "huge-field"])
def test_malformed_multipart(client, runtime, ctype, raw):
    p = empty_project(client)
    res = client.post(f"/api/projects/{p['id']}/clips", content=raw, headers={"content-type": ctype})
    refused(res, runtime, 400, 413, 415, 422)
    assert get(client, p) == p


def test_huge_json_body(client, runtime):
    raw = json.dumps(creation(name="x" * (3 * 1024 * 1024))).encode()
    headers = {"content-type": "application/json"}
    refused(client.post("/api/projects", content=raw, headers=headers), runtime, 413, 422)
    refused(client.post("/api/projects", content=iter([raw]), headers=headers), runtime, 413, 422)  # chunked


# ---------------------------------------------------------------- media, caching, withdrawal

def test_media_ranges_and_cache(client, drafted, runtime):
    url = clip(drafted, "C05")["proxy_url"]
    res = client.get(url)
    assert res.status_code == 200 and "no-store" in res.headers.get("cache-control", "")
    part = client.get(url, headers={"range": "bytes=0-3"})
    assert part.status_code == 206 and part.content == res.content[:4]
    for bad in ("bytes=999999999-", "bytes=abc", "bytes=5-2", "bytes=-0", "bytes=0-1,0-1,0-1"):
        clean(client.get(url, headers={"range": bad}), runtime)


def test_withdrawal_revokes_everything(client, drafted, runtime):
    p = patch(client, drafted, "C05", note="private-note", review={
        "status": "confirmed", "confirmed_tags": ["dance"], "basis": "private-basis",
        "organiser_note": "private-context"})
    p = approve(client, draft(client, p))
    assert "C05" in head(p)["clip_ids"]
    c = clip(p, "C05")
    urls = [c["proxy_url"], c["thumbnail_url"], *[f["url"] for f in c["frames"]]]
    assert all(client.get(u).status_code == 200 for u in urls)
    job = export(client, p)
    assert job["status"] == "done" and client.get(job["output_url"]).status_code == 200
    old_head = p["head_id"]

    p = patch(client, p, "C05", rights=WITHDRAWN)
    c = clip(p, "C05")
    assert c["status"] == "withdrawn" and c["eligible"] is False
    assert c["proxy_url"] is None and c["thumbnail_url"] is None and c["frames"] == []
    assert p["approved_revision_id"] is None
    assert next(r for r in p["revisions"] if r["id"] == old_head)["blocked_ids"] == ["C05"]
    assert p["coverage"]["mean_q"] is None
    for u in urls:
        refused(client.get(u), runtime, 403, 404)
        refused(client.get(u, headers={"range": "bytes=0-3"}), runtime, 403, 404)
    d = runtime / "media" / p["id"] / "C05"
    assert not [f for f in d.rglob("*") if f.is_file()], "derivatives kept after withdrawal"
    a = f"/api/projects/{p['id']}"
    after = check_job(client.get(f"{a}/jobs/{job['id']}").json())
    assert after["output_url"] is None
    refused(client.get(job["output_url"]), runtime, 403, 404, 409)
    history = client.get(f"{a}/clips/C05/reviews")
    assert history.status_code in (200, 403, 404)
    assert "private-context" not in history.text and "private-basis" not in history.text

    res = client.patch(f"{a}/clips/C05", json=body(p, rights={"local": True, "external": False, "public": False}))
    err(res, 403, "rights_blocked")
    res = client.post(f"{a}/approve", json=body(p, revision_id=old_head))
    assert res.status_code in (403, 409, 422), res.text
    res = client.post(f"{a}/exports", json=body(p, revision_id=old_head, format="edl", audience="local"))
    assert res.status_code in (403, 409), res.text
    res = client.post(f"{a}/revisions", json=body(p, operation="swap", incoming="C05", outgoing="C03"))
    assert res.status_code in (403, 422), res.text
    p2 = draft(client, p)
    assert "C05" not in head(p2)["clip_ids"]
    res = client.post(f"{a}/revisions", json=body(p2, operation="undo"))
    assert res.status_code in (201, 403, 422), res.text
    now = get(client, p)
    assert res.status_code != 201 or "C05" not in head(now)["clip_ids"], "undo resurrected withdrawn media"


def test_withdrawal_while_export_queued(client, drafted, runtime):
    p = approve(client, drafted)
    res = post(client, p, "exports", status=202, revision_id=p["head_id"], format="mp4", audience="local")
    job_id = res.json()["id"]
    p = patch(client, p, "C05", rights=WITHDRAWN)
    job = wait_job(client, p, job_id, 60)
    assert job["output_url"] is None
    refused(client.get(f"/api/projects/{p['id']}/jobs/{job_id}/download"), runtime, 403, 404, 409)


def test_approval_change_kills_download(client, drafted, runtime):
    p = approve(client, drafted)
    job = export(client, p)
    assert job["status"] == "done"
    rev(client, p, "lock", clip_id="C06")
    res = client.get(f"/api/projects/{p['id']}/jobs/{job['id']}")
    assert res.json()["output_url"] is None
    refused(client.get(job["output_url"]), runtime, 403, 404, 409)


def test_replay_after_withdrawal(client, sample_pack, runtime):
    p = sample(client)
    a = f"/api/projects/{p['id']}"
    d_payload = body(p, locked_ids=[])
    old = client.post(f"{a}/draft", json=d_payload)
    assert old.status_code == 201
    p = old.json()
    n_payload = body(p, note="private-note", review={
        "status": "confirmed", "confirmed_tags": ["dance"], "basis": "private-basis",
        "organiser_note": "private-context"})
    n_old = client.patch(f"{a}/clips/C05", json=n_payload)
    assert n_old.status_code == 200
    p = n_old.json()
    old_urls = [clip(p, "C05")["proxy_url"], clip(p, "C05")["thumbnail_url"]]
    p = patch(client, p, "C05", rights=WITHDRAWN)
    for res in (client.post(f"{a}/draft", json=d_payload), client.patch(f"{a}/clips/C05", json=n_payload)):
        clean(res, runtime)
        assert res.status_code in (200, 201, 403), res.text
        if res.status_code != 403:
            c = clip(res.json(), "C05")
            assert c["proxy_url"] is None and c["thumbnail_url"] is None and c["frames"] == [], c
        assert "private-context" not in res.text and "private-basis" not in res.text, "replay reveals withdrawn text"
    for u in old_urls:
        refused(client.get(u), runtime, 403, 404)
    assert get(client, p) == p, "replay had an effect"


def test_withdrawal_is_per_project(client, sample_pack):
    a, b = sample(client), sample(client)
    patch(client, a, "C05", rights=WITHDRAWN)
    assert client.get(clip(b, "C05")["proxy_url"]).status_code == 200
