"""Import, playback, export and withdrawal through the real app, with real FFmpeg files."""
import json
import re
import shutil
import subprocess
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient

from api import config, exports, jobs, media, store
from api.main import app

TAGS = ("repair", "dance", "reaction", "award", "welcome")
VIDEO = "video/mp4"


def lavfi(path, number=0, seconds=5, extra=()):
    source = f"testsrc2=size=320x180:rate=30:duration={seconds},hue=h={number * 60}:s={1 + number % 2}"
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-f", "lavfi", "-i", source, *extra, "-c:v", "libx264",
                    "-preset", "ultrafast", "-pix_fmt", "yuv420p", str(path)], check=True)
    return path


@pytest.fixture(scope="session")
def sources(tmp_path_factory):
    folder = tmp_path_factory.mktemp("sources")
    return [lavfi(folder / f"{n}.mp4", n, 4.5 + n / 10) for n in range(6)]


@pytest.fixture(scope="session")
def proxies(sources, tmp_path_factory):
    """Six normalised shots, made once: [(folder, normalise result)]."""
    folder = tmp_path_factory.mktemp("proxies")
    with ThreadPoolExecutor() as pool:
        made = list(pool.map(lambda n: media.normalise(sources[n], 0, folder / str(n)), range(len(sources))))
    return [(folder / str(n) / result["media_version"], result) for n, result in enumerate(made)]


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("MC_RUNTIME", str(tmp_path / "run time"))
    with TestClient(app, base_url="http://127.0.0.1:8000") as c:
        yield c


def rid():
    return uuid.uuid4().hex


def new_project(client):
    body = {"request_id": rid(), "name": "Test", "priorities": ["repair"], "fps": 30, "target_frames": 600}
    return client.post("/api/projects", json=body).json()


def get(client, project):
    return client.get(f"/api/projects/{project['id']}").json()


def send(client, method, project, path, body, code):
    body = {"base_version": get(client, project)["state_version"], "request_id": rid(), **body}
    reply = client.request(method, f"/api/projects/{project['id']}{path}", json=body)
    assert reply.status_code == code, reply.text
    return reply.json()


def upload(client, project, source, name="clip.mp4", kind=VIDEO, data=None, **changes):
    fields = {"base_version": str(get(client, project)["state_version"]), "request_id": rid(), "title": "A shot",
              "source_order": "1", "start_ms": "0", "local_approved": "true", **changes}
    fields = {k: v for k, v in fields.items() if v is not None}
    data = source.read_bytes() if data is None else data
    return client.post(f"/api/projects/{project['id']}/clips", data=fields, files={"file": (name, data, kind)})


def ended(client, job, seconds=40):
    stop = time.monotonic() + seconds
    while time.monotonic() < stop:
        now = client.get(f"/api/projects/{job['project_id']}/jobs/{job['id']}").json()
        if now["status"] not in ("queued", "running"):
            return now
        time.sleep(0.05)
    raise AssertionError(f"job still {now['status']}")


def files(*parts):
    return [p for p in config.runtime().joinpath(*parts).rglob("*") if p.is_file()]


def withdraw(client, project, clip_id):
    return send(client, "PATCH", project, f"/clips/{clip_id}",
                {"rights": {"local": False, "external": False, "public": False}}, 200)


def confirm(client, project, clip_id, tag):
    send(client, "PATCH", project, f"/clips/{clip_id}", {
        "ratings": {"clarity": 4, "stability": 4, "framing": 4},
        "review": {"status": "confirmed", "confirmed_tags": [tag], "basis": "Seen", "organiser_note": ""}}, 200)


@pytest.fixture
def cut(client, proxies):
    """A project with six ready shots and an approved cut of the first five. Skips only the import step."""
    project = new_project(client)

    def fill(conn):
        for n, (folder, result) in enumerate(proxies):
            clip_id = store.add_clip(conn, project["id"], f"Shot {n}", 60 - n, "recording", 0)
            store.update_clip(conn, project["id"], clip_id, status="ready", **result)
            store.add_review(conn, project["id"], clip_id, status="confirmed", confirmed_tags=[TAGS[n % 5]])
            store.set_ratings(conn, project["id"], clip_id, dict.fromkeys(("clarity", "stability", "framing"), 5 - n // 5))
            shutil.copytree(folder, config.clip_dir(project["id"], clip_id, result["media_version"]))

    store.system_change(project["id"], fill)
    draft = send(client, "POST", project, "/draft", {"locked_ids": []}, 201)
    return send(client, "POST", project, "/approve", {"revision_id": draft["head_id"]}, 200)


def start_export(client, project, fmt="mp4", audience="local", code=202, revision=None):
    return send(client, "POST", project, "/exports",
                {"revision_id": revision or project["head_id"], "format": fmt, "audience": audience}, code)


# ---- the whole path ----

def test_upload_review_draft_approve_render_download_withdraw(client, sources, tmp_path):
    project, imports = new_project(client), []
    for n, source in enumerate(sources[:5]):
        reply = upload(client, project, source, source_order=str(50 - n), start_ms=str(n * 100), title=f" Shot {n} ")
        assert reply.status_code == 202, reply.text
        imports.append(reply.json())
        assert imports[-1]["type"] == "media" and imports[-1]["output_url"] is None
    assert [ended(client, job)["status"] for job in imports] == ["done"] * 5
    clips = get(client, project)["clips"]
    assert [c["status"] for c in clips] == ["ready"] * 5
    assert all(c["rights"] == {"local": True, "external": False, "public": False} for c in clips)
    assert all(c["review"]["status"] == "pending" and c["ratings"] is None for c in clips)
    assert sorted(c["first_frame"] for c in clips) == [0, 3, 6, 9, 12]
    for clip, tag in zip(clips, TAGS):
        confirm(client, project, clip["id"], tag)
    head = send(client, "POST", project, "/draft", {"locked_ids": []}, 201)["head_id"]
    approved = send(client, "POST", project, "/approve", {"revision_id": head}, 200)
    order = approved["revisions"][-1]["clip_ids"]
    assert order == [c["id"] for c in clips]  # playback order is source order, not upload order

    edl, mp4 = (ended(client, start_export(client, approved, fmt)) for fmt in ("edl", "mp4"))
    assert (edl["status"], mp4["status"]) == ("done", "done")
    assert get(client, project)["state_version"] == approved["state_version"]
    cut_list = client.get(edl["output_url"])
    assert "attachment" in cut_list.headers["content-disposition"] and cut_list.json()["clip_ids"] == order
    assert str(config.runtime()) not in cut_list.text and "source" not in cut_list.text
    video = client.get(mp4["output_url"])
    assert "attachment" in video.headers["content-disposition"] and video.headers["cache-control"] == "no-store"
    saved = tmp_path / "download.mp4"
    saved.write_bytes(video.content)
    in_order = [config.clip_dir(project["id"], c["id"], c["media_version"]) / "proxy.mp4" for c in clips]
    seen = exports.verify_reel(saved, in_order)
    assert seen["frames"] == 600 and seen["duration"] == 20 and seen["has_audio"] is False

    gone = clips[2]
    assert client.get(gone["proxy_url"]).status_code == 200
    withdraw(client, project, gone["id"])
    assert client.get(gone["proxy_url"]).status_code == 403
    for job in (edl, mp4):
        assert client.get(job["output_url"]).status_code == 403
        assert ended(client, job)["status"] == "cancelled"
    assert not files("media", project["id"], gone["id"]) and not files("originals", project["id"], gone["id"])
    assert not files("exports")
    assert client.get(clips[0]["proxy_url"]).status_code == 200  # the other shots still play


# ---- import ----

@pytest.mark.parametrize("changes, code, error", [
    ({"local_approved": "false"}, 403, "rights_blocked"),
    ({"local_approved": "True"}, 403, "rights_blocked"),
    ({"local_approved": "1"}, 403, "rights_blocked"),
    ({"local_approved": None}, 422, "invalid_input"),
    ({"extra": "x"}, 422, "invalid_input"),
    ({"title": "   "}, 422, "invalid_input"),
    ({"title": "x" * 101}, 422, "invalid_input"),
    ({"request_id": ""}, 422, "invalid_input"),
    ({"source_order": "0"}, 422, "invalid_input"),
    ({"source_order": "true"}, 422, "invalid_input"),
    ({"start_ms": "-1"}, 422, "invalid_input"),
    ({"start_ms": "1.5"}, 422, "invalid_input"),
    ({"start_ms": "9" * 5000}, 422, "invalid_input"),
    ({"start_ms": ["0", "1"]}, 422, "invalid_input"),
    ({"base_version": "99"}, 409, "stale_version"),
    ({"name": "clip.avi"}, 415, "unsupported_media"),
    ({"name": "clip.mp4.exe"}, 415, "unsupported_media"),
    ({"kind": "text/html"}, 415, "unsupported_media"),
    ({"data": b""}, 415, "unsupported_media"),
])
def test_refused_upload_leaves_nothing(client, sources, changes, code, error):
    project = new_project(client)
    reply = upload(client, project, sources[0], **changes)
    assert (reply.status_code, reply.json()["error"]["code"]) == (code, error)
    assert get(client, project) == project and not files("uploads") and not files("originals")


@pytest.mark.parametrize("cap", [1000, 40_000])  # over the form cap mid-stream, and only just over the file cap
def test_size_cap_counts_real_bytes(client, monkeypatch, cap):
    monkeypatch.setattr(media, "MAX_BYTES", cap)
    project, read = new_project(client), []

    def body():  # chunked: there is no Content-Length to trust
        head = {"base_version": "1", "request_id": "r", "title": "t", "source_order": "1", "start_ms": "0",
                "local_approved": "true"}
        for name, value in head.items():
            yield f'--b\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'.encode()
        yield b'--b\r\nContent-Disposition: form-data; name="file"; filename="a.mp4"\r\n\r\n'
        for _ in range(3 if cap == 1000 else 41):
            read.append(1)
            yield b"x" * (1024 if cap == 40_000 else 100_000)
        yield b"\r\n--b--\r\n"

    reply = client.post(f"/api/projects/{project['id']}/clips", content=body(),
                        headers={"Content-Type": "multipart/form-data; boundary=b"})
    assert (reply.status_code, reply.json()["error"]["code"]) == (413, "too_large")
    assert not files("uploads") and not files("originals") and get(client, project)["clips"] == []


def test_upload_replay_is_one_clip_and_a_changed_file_is_refused(client, sources):
    project = new_project(client)
    same = {"base_version": "1", "request_id": "once"}
    first = upload(client, project, sources[0], **same)
    ended(client, first.json())
    again = upload(client, project, sources[0], **same)
    assert (again.status_code, again.json()) == (first.status_code, first.json())
    other = upload(client, project, sources[1], **same)
    assert (other.status_code, other.json()["error"]["code"]) == (409, "request_id_reused")
    assert len(get(client, project)["clips"]) == 1 and len(files("originals")) == 1 and not files("uploads")


@pytest.mark.parametrize("kind", ["corrupt", "short"])
def test_bad_video_becomes_a_failed_clip(client, tmp_path, kind):
    source = tmp_path / "in.mp4"
    source.write_bytes(b"not a video at all") if kind == "corrupt" else lavfi(source, seconds=2)
    project = new_project(client)
    job = ended(client, upload(client, project, source).json())
    assert job["status"] == "failed" and job["error_code"] in ("unsupported_media", "invalid_input")
    after = get(client, project)
    assert after["clips"][0]["status"] == "failed" and after["clips"][0]["reason"] == job["message"]
    assert after["clips"][0]["proxy_url"] is None and after["state_version"] == 3
    assert str(config.runtime()) not in json.dumps(job) and not files("media") and not files("originals")


@pytest.mark.parametrize("obeys", [True, False])
def test_clip_withdrawn_during_import_never_becomes_ready(client, sources, monkeypatch, obeys):
    """Also when FFmpeg finishes just after the withdrawal and ignores the stop signal."""
    begun, real = threading.Event(), media.normalise

    def slow(source, start_ms, dest, cancel):
        begun.set()
        assert cancel.wait(20)
        return real(source, start_ms, dest, cancel if obeys else None)

    monkeypatch.setattr(media, "normalise", slow)
    project = new_project(client)
    job = upload(client, project, sources[0]).json()
    assert begun.wait(20)
    withdraw(client, project, job["clip_id"])
    assert ended(client, job)["status"] == "cancelled"
    jobs.stop()  # wait for the worker to finish its own cleanup
    assert get(client, project)["clips"][0]["status"] == "withdrawn"
    assert not files("media") and not files("originals")


# ---- playback ----

@pytest.mark.parametrize("asked, code, part", [
    (None, 200, slice(None)), ("bytes=0-99", 206, slice(0, 100)), ("bytes=100-", 206, slice(100, None)),
    ("bytes=-50", 206, slice(-50, None)), ("bytes=5-99999999999", 206, slice(5, None)),
    ("bytes=-99999999999", 206, slice(None)), ("bytes=99999999999-", 416, None), ("bytes=-0", 416, None),
    ("bytes=0-1,5-6", 200, slice(None)), ("bytes=9-3", 200, slice(None)), ("bytes=-", 200, slice(None)),
    ("bytes=" + "9" * 5000 + "-", 200, slice(None)),
])
def test_byte_ranges(client, cut, asked, code, part):
    clip = cut["clips"][0]
    whole = (config.clip_dir(cut["id"], clip["id"], clip["media_version"]) / "proxy.mp4").read_bytes()
    reply = client.get(clip["proxy_url"], headers={"Range": asked} if asked else {})
    assert reply.status_code == code and reply.headers["cache-control"] == "no-store"
    if code == 416:
        assert reply.headers["content-range"] == f"bytes */{len(whole)}"
        return
    assert reply.content == whole[part] and reply.headers["content-type"] == VIDEO
    if code == 206:
        first = part.indices(len(whole))[0]
        assert reply.headers["content-range"] == f"bytes {first}-{first + len(reply.content) - 1}/{len(whole)}"


def test_playback_is_scoped_to_project_version_and_name(client, cut):
    clip, other = cut["clips"][0], new_project(client)
    base = f"/api/projects/{cut['id']}/clips/{clip['id']}/media/{clip['media_version']}"
    assert [client.get(f"{base}/{name}").status_code for name in media.ASSETS] == [200] * 5
    for url in (f"{base}/PROXY.MP4", f"{base}/cut.txt", f"{base}/..%2F..%2Fapp.sqlite3", f"{base}/proxy.mp4%00",
                base.replace(clip["media_version"], cut["clips"][1]["media_version"]) + "/proxy.mp4",
                base.replace(clip["media_version"], "..") + "/proxy.mp4",
                base.replace(cut["id"], other["id"]) + "/proxy.mp4"):
        reply = client.get(url)
        assert reply.status_code == 404 and reply.json()["error"]["code"] == "not_found", url


def test_practice_serves_exactly_three_files(client):
    folder = config.runtime() / "practice"
    folder.mkdir(parents=True)
    for name in ("01.mp4", "04.mp4"):
        (folder / name).write_bytes(b"video")
    assert client.get("/api/practice/01.mp4").content == b"video"
    assert client.get("/api/practice/02.mp4").json()["error"]["code"] == "sample_unavailable"
    assert client.get("/api/practice/04.mp4").status_code == 404


# ---- export ----

def test_only_the_approved_head_can_be_exported(client, cut):
    first = cut["head_id"]
    assert start_export(client, cut, revision="r99", code=409)["error"]["code"] == "not_approved"
    locked = send(client, "POST", cut, "/revisions", {"operation": "lock", "clip_id": cut["clips"][1]["id"]}, 201)
    for revision in (first, locked["head_id"]):
        assert start_export(client, cut, revision=revision, code=409)["error"]["code"] == "not_approved"
    start_export(client, cut, fmt="gif", code=422)


def test_public_export_needs_public_rights_on_every_shot(client, cut):
    assert start_export(client, cut, "edl", "public", 403)["error"]["code"] == "rights_blocked"
    chosen = cut["revisions"][-1]["clip_ids"]
    for clip_id in chosen:
        send(client, "PATCH", cut, f"/clips/{clip_id}", {"rights": {"local": True, "external": False, "public": True}}, 200)
    send(client, "POST", cut, "/approve", {"revision_id": cut["head_id"]}, 200)
    job = ended(client, start_export(client, cut, "edl", "public"))
    assert client.get(job["output_url"]).status_code == 200
    send(client, "PATCH", cut, f"/clips/{chosen[0]}", {"rights": {"local": True, "external": False, "public": False}}, 200)
    assert client.get(job["output_url"]).status_code == 409  # approval went with the right
    send(client, "POST", cut, "/approve", {"revision_id": cut["head_id"]}, 200)
    assert client.get(job["output_url"]).status_code == 403


def test_export_replay_makes_one_job(client, cut):
    body = {"base_version": cut["state_version"], "request_id": "e1", "revision_id": cut["head_id"], "format": "edl",
            "audience": "local"}
    url = f"/api/projects/{cut['id']}/exports"
    first, again = client.post(url, json=body), client.post(url, json=body)
    assert first.status_code == again.status_code == 202 and first.json() == again.json()
    assert client.post(url, json={**body, "format": "mp4"}).json()["error"]["code"] == "request_id_reused"


@pytest.mark.parametrize("fmt", ["edl", "mp4"])
@pytest.mark.parametrize("damage", ["missing", "changed"])
def test_damaged_source_fails_the_export(client, cut, fmt, damage):
    clip = next(c for c in cut["clips"] if c["id"] == cut["revisions"][-1]["clip_ids"][3])
    proxy = config.clip_dir(cut["id"], clip["id"], clip["media_version"]) / "proxy.mp4"
    proxy.unlink() if damage == "missing" else shutil.copy(proxy.parents[2] / cut["clips"][0]["id"]
                                                          / cut["clips"][0]["media_version"] / "proxy.mp4", proxy)
    job = ended(client, start_export(client, cut, fmt))
    assert (job["status"], job["error_code"], job["output_url"]) == ("failed", "unsupported_media", None)
    assert clip["id"] in job["message"] and not files("exports")
    assert client.get(f"/api/projects/{cut['id']}/jobs/{job['id']}/download").status_code == 409


@pytest.mark.parametrize("change", ["priorities", "withdraw"])
@pytest.mark.parametrize("obeys", [True, False])
def test_change_during_render_cancels_it(client, cut, monkeypatch, change, obeys):
    begun, real = threading.Event(), exports.render

    def slow(proxies, dest, cancel):
        begun.set()
        assert cancel.wait(20)
        if obeys:
            real(proxies, dest, cancel)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(b"finished anyway")

    monkeypatch.setattr(exports, "render", slow)
    job = start_export(client, cut)
    assert begun.wait(20)
    clip_id = cut["revisions"][-1]["clip_ids"][0]
    if change == "withdraw":
        withdraw(client, cut, clip_id)
    else:
        send(client, "PATCH", cut, "", {"priorities": []}, 200)
    assert ended(client, job)["status"] == "cancelled"
    jobs.stop()
    assert not files("exports")
    assert client.get(f"/api/projects/{cut['id']}/jobs/{job['id']}/download").status_code in (403, 409)
    if change == "withdraw":
        assert not files("media", cut["id"], clip_id)


def test_withdrawal_during_a_real_render_stops_ffmpeg(client, cut):
    job = start_export(client, cut)
    while not list(config.runtime().glob("exports/*/.render-*")):  # FFmpeg's working folder
        time.sleep(0.01)
    withdraw(client, cut, cut["revisions"][-1]["clip_ids"][0])
    assert ended(client, job)["status"] == "cancelled" and not files("exports")


def test_a_change_makes_a_finished_export_undownloadable_for_good(client, cut):
    job = ended(client, start_export(client, cut, "edl"))
    assert client.get(job["output_url"]).status_code == 200
    changed = send(client, "PATCH", cut, "", {"priorities": []}, 200)
    assert client.get(job["output_url"]).status_code == 409
    send(client, "POST", cut, "/approve", {"revision_id": changed["head_id"]}, 200)
    assert client.get(job["output_url"]).status_code == 409


def test_a_file_held_open_by_a_player_is_deleted_once_released(client, cut):
    clip = cut["clips"][0]
    held = (config.clip_dir(cut["id"], clip["id"], clip["media_version"]) / "proxy.mp4").open("rb")
    threading.Timer(0.5, held.close).start()
    withdraw(client, cut, clip["id"])
    assert not files("media", cut["id"], clip["id"])


def test_withdrawal_does_not_wait_for_an_open_ai_call(client, cut, monkeypatch):
    begun, release, told = threading.Event(), threading.Event(), []

    def hang(job_id, project_id, payload, cancel):
        begun.set()
        release.wait(20)
        told.append(cancel.is_set())

    monkeypatch.setitem(jobs._handlers, "analysis", hang)
    clip_id, made = cut["clips"][0]["id"], []
    store.system_change(cut["id"], lambda conn: made.append(store.add_job(conn, cut["id"], "analysis", clip_id=clip_id)))
    jobs.submit(made[0])
    assert begun.wait(20)
    try:
        start = time.monotonic()
        withdraw(client, cut, clip_id)
        assert time.monotonic() - start < 3 and not files("media", cut["id"], clip_id)
    finally:
        release.set()
    jobs.stop()
    assert told == [True]
    assert client.get(f"/api/projects/{cut['id']}/jobs/{made[0]}").json()["status"] == "cancelled"


# ---- the pool ----

def test_restart_fails_interrupted_work_and_finishes_deletions(client, cut):
    jobs.stop()
    made = {}

    def leave_running(conn):
        made["clip"] = store.add_clip(conn, cut["id"], "Half", 9, "recording", 0)
        made["media"] = store.add_job(conn, cut["id"], "media", clip_id=made["clip"], payload={})
        made["mp4"] = store.add_job(conn, cut["id"], "mp4", revision_id=cut["head_id"], payload={"audience": "local"})
        store.set_job(conn, made["media"], "running")
        store.withdraw_clip(conn, cut["id"], cut["clips"][0]["id"])  # the app died before purge_clip

    store.system_change(cut["id"], leave_running)
    half = config.original_dir(cut["id"], made["clip"])
    for left in (half / "a.mp4", config.runtime() / "uploads" / "x", config.export_path(cut["id"], made["mp4"], "mp4"),
                 config.export_path(cut["id"], "x", "edl").parent / ".render-1" / "0.mp4"):
        left.parent.mkdir(parents=True, exist_ok=True)
        left.write_bytes(b"x")
    jobs.start()
    for kind in ("media", "mp4"):
        job = client.get(f"/api/projects/{cut['id']}/jobs/{made[kind]}").json()
        assert (job["status"], job["error_code"]) == ("failed", "interrupted")
    clip = next(c for c in get(client, cut)["clips"] if c["id"] == made["clip"])
    assert clip["status"] == "failed" and "Import the file again" in clip["reason"]
    assert not files("originals") and not files("uploads") and not files("exports")
    assert not files("media", cut["id"], cut["clips"][0]["id"]) and files("media", cut["id"], cut["clips"][1]["id"])


def test_pool_runs_two_jobs_at_once_and_hides_crash_details(client, cut, monkeypatch, caplog):
    running, most, gate = [], [], threading.Event()

    def crash(job_id, project_id, payload, cancel):
        running.append(job_id)
        most.append(len(running))
        gate.wait(10)
        running.remove(job_id)
        raise OSError(r"C:\Users\someone\secret.mp4")

    monkeypatch.setitem(jobs._handlers, "edl", crash)
    made = [start_export(client, cut, "edl") for _ in range(4)]
    time.sleep(0.3)
    assert len(running) == jobs.WORKERS == 2
    gate.set()
    for job in made:
        job = ended(client, job)
        assert job["status"] == "failed" and job["error_code"] == "internal" and "secret" not in job["message"]
    assert max(most) == 2 and "secret" not in caplog.text and not re.search(r"Traceback", caplog.text)
