"""Consent gate and analysis job. The transport is always fake; a real socket off this machine fails the test."""
import json
import socket
import threading
import time

import httpx
import pytest
from fastapi.testclient import TestClient
from google import genai

from api import config, jobs, store, vision
from api.main import app

MODEL, KEY, VERSION = "test-model", "test-secret-key", "aaaa000011112222"
STILLS = {ms: b"\xff\xd8\xff still " + str(ms).encode() for ms in (500, 2000, 3500)}
FIELDS = {"suggestion": "repair", "observation": "Two people adjust a cable.", "evidence_ms": [500, 2000],
          "needs_review": True}
HUMAN = {"status": "confirmed", "confirmed_tags": ["entry"], "basis": "I was there", "organiser_note": "Doors at six."}


class Fake:
    """Replaces genai.Client. Each step is a reply, an exception, or a function that runs mid-call and returns one."""

    def __init__(self):
        self.steps, self.calls, self.models = [], [], self

    def __call__(self, **kwargs):
        return self

    def generate_content(self, **kwargs):
        self.calls.append(kwargs)
        step = self.steps.pop(0) if self.steps else FIELDS
        step = step() if callable(step) else step
        if isinstance(step, Exception):
            raise step
        return type("Reply", (), {"text": step if isinstance(step, str) else json.dumps(step)})()

    def close(self):
        pass


@pytest.fixture
def world(tmp_path, monkeypatch):
    monkeypatch.setenv("MC_RUNTIME", str(tmp_path))
    monkeypatch.setenv("GEMINI_API_KEY", KEY)
    monkeypatch.setenv("GEMINI_MODEL", MODEL)
    monkeypatch.delenv("MC_OFFLINE", raising=False)
    monkeypatch.setattr(vision, "RETRY_DELAY", 0)
    escaped, connect = [], socket.socket.connect

    def local_only(sock, address):
        if address[0] not in ("127.0.0.1", "::1"):  # asyncio opens a loopback pair on Windows
            escaped.append(address)
            raise AssertionError("tried to leave the machine")
        return connect(sock, address)

    monkeypatch.setattr(socket.socket, "connect", local_only)
    fake = Fake()
    monkeypatch.setattr(genai, "Client", fake)
    with TestClient(app, base_url="http://127.0.0.1:8000") as client:
        yield World(client, fake)
    assert not escaped


class World:
    def __init__(self, client, fake):
        self.client, self.fake, self.count = client, fake, 0
        _, project = store.create_project("new", {"test": 1}, "Fest", ["repair"], self._fill)
        self.id = project["id"]
        self.url = f"/api/projects/{self.id}"

    @staticmethod
    def _fill(conn, project_id):
        store.add_clip(conn, project_id, "Projector", 1, "recording", 0, clip_id="C01")
        store.update_clip(conn, project_id, "C01", status="ready", media_version=VERSION, frame_count=120,
                          right_external=1)
        World.stills(project_id, VERSION)

    @staticmethod
    def stills(project_id, version):
        folder = config.clip_dir(project_id, "C01", version)
        folder.mkdir(parents=True)
        for ms, data in STILLS.items():
            (folder / f"{ms}.jpg").write_bytes(data)

    @property
    def project(self):
        return self.client.get(self.url).json()

    @property
    def review(self):
        return self.project["clips"][0]["review"]

    def change(self, **columns):
        store.system_change(self.id, lambda conn: store.update_clip(conn, self.id, "C01", **columns))

    def withdraw(self):
        store.system_change(self.id, lambda conn: store.withdraw_clip(conn, self.id, "C01"))

    def body(self, **changes):
        self.count += 1
        body = {"base_version": self.project["state_version"], "request_id": f"a{self.count}", "provider": "gemini",
                "model_id": MODEL, "media_version": VERSION, "evidence_ms": [500, 2000, 3500], "consent": True}
        return body | changes

    def ask(self, **changes):
        return self.client.post(self.url + "/clips/C01/analysis", json=self.body(**changes))

    def patch(self, **fields):
        self.count += 1
        reply = self.client.patch(self.url + "/clips/C01", json={
            "base_version": self.project["state_version"], "request_id": f"a{self.count}", **fields})
        assert reply.status_code == 200, reply.text
        return reply.json()

    def finish(self, reply):
        assert reply.status_code == 202, reply.text
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            job = self.client.get(f"{self.url}/jobs/{reply.json()['id']}").json()
            if job["status"] not in ("queued", "running"):
                return job
            time.sleep(0.02)
        raise AssertionError("the job did not end")

    def rows(self, sql, *args):
        with store.connect() as conn:
            return [tuple(row) for row in conn.execute(sql, args)]


def refused(reply, status, code):
    assert (reply.status_code, reply.json()["error"]["code"]) == (status, code), reply.text


def test_provider_shape(world, monkeypatch):
    url = world.url + "/provider"
    assert world.client.get(url).json() == {"available": True, "provider": "gemini", "model_id": MODEL}
    refused(world.client.get("/api/projects/nope/provider"), 404, "not_found")
    off = {"available": False, "provider": "gemini", "model_id": None}
    monkeypatch.setenv("MC_OFFLINE", "1")
    assert world.client.get(url).json() == off
    monkeypatch.delenv("MC_OFFLINE")
    monkeypatch.delenv("GEMINI_API_KEY")
    assert world.client.get(url).json() == off


def test_suggestion_is_stored_with_provenance_and_consent(world):
    before = world.project
    reply = world.ask()
    job = world.finish(reply)
    assert (job["status"], job["type"], job["clip_id"], job["output_url"]) == ("done", "analysis", "C01", None)
    review = world.review
    assert review == {"proposal": FIELDS | {"source": "gemini", "model_id": MODEL,
                                            "prompt_version": vision.PROMPT_VERSION},
                      "confirmed_tags": [], "basis": "", "organiser_note": "", "status": "pending"}
    assert world.project["state_version"] == before["state_version"] + 1
    assert world.project["coverage"]["covered"] == []

    call, = world.fake.calls
    parts = call["contents"][0].parts
    assert [p.inline_data.data for p in parts if p.inline_data] == list(STILLS.values())
    assert "Projector" not in str(call) and "Fest" not in str(call)

    (detail,), = world.rows("SELECT detail FROM permission_audit WHERE project_id=? AND clip_id='C01' "
                            "AND event='analysis_consent'", world.id)
    assert json.loads(detail) == {"clip_id": "C01", "media_version": VERSION, "evidence_ms": [500, 2000, 3500],
                                  "provider": "gemini", "model_id": MODEL, "prompt_version": vision.PROMPT_VERSION,
                                  "job_id": job["id"]}


@pytest.mark.parametrize("change", [
    {"consent": False}, {"consent": 1}, {"consent": "true"}, {"consent": None},
    {"evidence_ms": [500, 2000]}, {"evidence_ms": [2000, 500, 3500]}, {"evidence_ms": [500.0, 2000, 3500]},
    {"evidence_ms": [500, 2000, 3500, 3500]}, {"evidence_ms": "500"},
    {"provider": "openai"}, {"model_id": "other-model"}, {"media_version": "bbbb000011112222"},
    {"media_version": "../../secret"}, {"base_version": True}, {"base_version": "1"}, {"extra": 1}, {"request_id": ""},
])
def test_anything_but_the_exact_consent_is_refused(world, change):
    refused(world.ask(**change), 422, "invalid_input")
    assert not world.fake.calls and not world.rows("SELECT id FROM job")
    assert not world.rows("SELECT seq FROM permission_audit WHERE event LIKE 'analysis%'")


@pytest.mark.parametrize("missing", ["consent", "model_id", "media_version", "evidence_ms", "provider"])
def test_missing_fields_are_refused(world, missing):
    body = world.body()
    del body[missing]
    refused(world.client.post(world.url + "/clips/C01/analysis", json=body), 422, "invalid_input")
    assert not world.fake.calls


def test_rights_and_scope(world):
    refused(world.client.post(world.url + "/clips/C99/analysis", json=world.body()), 404, "not_found")
    refused(world.client.post("/api/projects/nope/clips/C01/analysis", json=world.body()), 404, "not_found")
    refused(world.ask(base_version=99), 409, "stale_version")
    world.change(right_external=0)
    refused(world.ask(), 403, "rights_blocked")
    world.change(right_external=1, right_local=0)
    refused(world.ask(), 403, "rights_blocked")
    world.change(right_local=1)
    world.withdraw()
    refused(world.ask(), 403, "rights_blocked")
    assert not world.fake.calls


@pytest.mark.parametrize("name,value", [("MC_OFFLINE", "1"), ("GEMINI_API_KEY", None), ("GEMINI_MODEL", None)])
def test_unconfigured_or_offline_sends_nothing_and_manual_review_works(world, monkeypatch, name, value):
    monkeypatch.delenv(name) if value is None else monkeypatch.setenv(name, value)
    refused(world.ask(), 503, "provider_unavailable")
    assert not world.fake.calls
    assert world.patch(review=HUMAN)["clips"][0]["review"] == HUMAN | {"proposal": None}


def test_replay_starts_nothing_twice_and_reuse_is_refused(world):
    body = world.body()
    url = world.url + "/clips/C01/analysis"
    first = world.client.post(url, json=body)
    world.finish(first)
    again = world.client.post(url, json=body)
    assert (again.status_code, again.json()["id"]) == (202, first.json()["id"])
    refused(world.client.post(url, json=body | {"model_id": "other"}), 409, "request_id_reused")
    assert len(world.fake.calls) == 1 and len(world.rows("SELECT id FROM job")) == 1


# What can change while the first attempt is in flight. Each must stop the retry.
def interruptions(world, monkeypatch):
    return {
        "external revoked": lambda: world.change(right_external=0),
        "local revoked": lambda: world.change(right_local=0),
        "withdrawn": world.withdraw,
        "version changed": lambda: world.change(media_version="bbbb000011112222"),
        "offline": lambda: monkeypatch.setenv("MC_OFFLINE", "1"),
        "key removed": lambda: monkeypatch.delenv("GEMINI_API_KEY"),
        "model changed": lambda: monkeypatch.setenv("GEMINI_MODEL", "other-model"),
        "job cancelled": lambda: store.system_change(world.id, lambda conn: store.cancel_clip_jobs(
            conn, world.id, "C01", ("analysis",))),
    }


NAMES = list(interruptions(type("W", (), {"withdraw": None}), None))


@pytest.mark.parametrize("name", NAMES)
@pytest.mark.parametrize("late_reply", [False, True])
def test_change_during_a_call_stops_the_retry_and_the_result(world, monkeypatch, name, late_reply):
    def step():
        interruptions(world, monkeypatch)[name]()
        return FIELDS if late_reply else httpx.ReadTimeout("slow")

    world.fake.steps = [step]
    job = world.finish(world.ask())
    assert job["status"] in ("failed", "cancelled")
    assert len(world.fake.calls) == 1, "a second send happened after the permission changed"
    assert world.review["proposal"] is None


def test_change_while_queued_sends_nothing(world):
    gate, holding = threading.Event(), [threading.Event() for _ in range(jobs.WORKERS)]
    for ready in holding:
        jobs._pool.submit(lambda ready=ready: (ready.set(), gate.wait(10)))
    for ready in holding:
        assert ready.wait(5)
    reply = world.ask()
    world.change(right_external=0)
    gate.set()
    assert world.finish(reply)["error_code"] == "rights_blocked"
    assert not world.fake.calls


def test_revoking_through_the_api_ends_the_old_consent_for_good(world):
    """Allowing it again later must not wake up a request made under the earlier permission."""
    def step():
        rights = {"local": True, "public": False}
        world.patch(rights=rights | {"external": False})
        world.patch(rights=rights | {"external": True})
        return httpx.ReadTimeout("slow")

    world.fake.steps = [step]
    assert world.finish(world.ask())["status"] == "cancelled"
    assert len(world.fake.calls) == 1 and world.review["proposal"] is None


def test_late_reply_leaves_the_human_decision_alone(world):
    def step():
        world.patch(review=HUMAN)
        return FIELDS

    world.fake.steps = [step]
    assert world.finish(world.ask())["status"] == "done"
    review = world.review
    assert {k: review[k] for k in HUMAN} == HUMAN
    assert review["proposal"]["suggestion"] == "repair"


@pytest.mark.parametrize("steps,calls", [
    ([httpx.ReadTimeout("slow"), httpx.ReadTimeout("slow")], 2),
    (["not json"], 1), ([FIELDS | {"needs_review": False}], 1), ([FIELDS | {"suggestion": "juggling"}], 1),
    ([FIELDS | {"observation": "x" * 181}], 1), ([FIELDS | {"rights": "all"}], 1),
    ([RuntimeError(f"bad key {KEY}")], 1),
])
def test_bad_replies_fail_visibly_and_manual_review_still_works(world, steps, calls):
    world.fake.steps = steps
    job = world.finish(world.ask())
    assert (job["status"], job["error_code"]) == ("failed", "provider_unavailable")
    assert KEY not in json.dumps(job) and "hand" in job["message"]
    assert len(world.fake.calls) == calls and world.review["proposal"] is None
    assert world.patch(review=HUMAN)["clips"][0]["review"]["confirmed_tags"] == ["entry"]


def test_retry_once_then_success(world):
    world.fake.steps = [httpx.ConnectError("down"), FIELDS]
    assert world.finish(world.ask())["status"] == "done"
    assert len(world.fake.calls) == 2


def test_cache_needs_consent_and_an_exact_match(world, monkeypatch):
    world.finish(world.ask())
    refused(world.ask(consent=False), 422, "invalid_input")
    world.change(right_external=0)
    refused(world.ask(), 403, "rights_blocked")
    world.change(right_external=1)
    assert world.finish(world.ask())["status"] == "done"
    assert len(world.fake.calls) == 1, "an identical consent reuses the stored suggestion"

    monkeypatch.setenv("GEMINI_MODEL", "newer-model")
    assert world.finish(world.ask(model_id="newer-model"))["status"] == "done"
    monkeypatch.setattr(vision, "PROMPT_VERSION", "vision-next")
    assert world.finish(world.ask(model_id="newer-model"))["status"] == "done"
    world.stills(world.id, "bbbb000011112222")
    world.change(media_version="bbbb000011112222")
    assert world.finish(world.ask(model_id="newer-model", media_version="bbbb000011112222"))["status"] == "done"
    assert len(world.fake.calls) == 4, "a new model, prompt or video each needs a new call"


def test_withdrawal_removes_the_cached_words(world):
    world.finish(world.ask())
    assert world.rows("SELECT seq FROM tag_review WHERE review LIKE '%adjust a cable%'")
    world.withdraw()
    for table in ("tag_review", "permission_audit", "job", "idempotency"):
        assert FIELDS["observation"] not in str(world.rows(f"SELECT * FROM {table}"))
