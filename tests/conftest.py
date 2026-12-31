"""Shared fixtures. Every test gets its own MC_RUNTIME, never the shared .runtime/."""
import hashlib
import json
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from api import config
from api.media import ASSETS

BASE_URL = "http://127.0.0.1:8000"


@pytest.fixture
def runtime(tmp_path, monkeypatch):
    monkeypatch.setenv("MC_RUNTIME", str(tmp_path / "runtime"))
    for name in ("MC_OFFLINE", "GEMINI_API_KEY", "GEMINI_MODEL"):  # a developer's own key must never reach a test
        monkeypatch.delenv(name, raising=False)
    config.runtime().mkdir()
    return config.runtime()


@pytest.fixture
def client(runtime):
    from api.main import app
    with TestClient(app, base_url=BASE_URL) as test_client:
        yield test_client


@pytest.fixture
def sample_pack(runtime):
    """TEST-ONLY MEDIA: the right names, hashes and layout, but the bytes are text and do not decode."""
    packs = {}
    for key in ("fest", "theatre"):
        clips = {}
        for clip in json.loads((config.REPO / "fixtures" / f"{key}.json").read_text("utf-8"))["clips"]:
            files = {name: f"test-only {key} {clip['id']} {name}".encode() for name in ASSETS}
            version = hashlib.sha256(files["proxy.mp4"]).hexdigest()[:16]
            folder = runtime / "samples" / key / clip["id"] / version
            folder.mkdir(parents=True)
            for name, data in files.items():
                (folder / name).write_bytes(data)
            clips[clip["id"]] = {"media_version": version, "first_frame": 0, "frame_count": 120}
        packs[key] = {"media_kind": "illustration", "clips": clips}
    (runtime / "samples" / "manifest.json").write_text(json.dumps({"version": 1, "packs": packs}), "utf-8")
    return runtime / "samples"


class Editor:
    """One browser tab: remembers the last project it saw and sends that version."""

    def __init__(self, client, project):
        self.client, self.project = client, project

    @property
    def path(self):
        return f"/api/projects/{self.project['id']}"

    def send(self, method, path, **body):
        body = {"base_version": self.project["state_version"], "request_id": uuid4().hex} | body
        response = self.client.request(method, self.path + path, json=body)
        if response.is_success and "clips" in response.json():
            self.project = response.json()
        return response

    def ok(self, method, path, **body):
        response = self.send(method, path, **body)
        assert response.is_success, response.text
        return self.project

    def draft(self, *locks):
        return self.ok("POST", "/draft", locked_ids=list(locks))

    def revise(self, operation, **fields):
        return self.ok("POST", "/revisions", operation=operation, **fields)

    def clip(self, clip_id):
        return next(c for c in self.project["clips"] if c["id"] == clip_id)

    def head(self):
        return next(r for r in self.project["revisions"] if r["id"] == self.project["head_id"])


@pytest.fixture
def open_sample(client, sample_pack):
    def opener(key="fest", mode="reviewed"):
        response = client.post("/api/samples", json={"request_id": uuid4().hex, "key": key, "mode": mode})
        assert response.status_code == 201, response.text
        return Editor(client, response.json())
    return opener


@pytest.fixture
def fest(open_sample):
    return open_sample()


def error_code(response, status):
    """Check the common error shape and return its code."""
    assert response.status_code == status, response.text
    error = response.json()["error"]
    assert response.json().keys() == {"error"} and error.keys() <= {"code", "message", "current_version"}
    assert error["message"]
    return error["code"]
