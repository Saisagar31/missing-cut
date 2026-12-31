import json
import socket
import subprocess
import sys

import httpx
import httpx2
import pytest
from google import genai
from google.genai import errors, types

from api import config, vision
from api.errors import ApiError

VOCAB = ("repair", "rehearsal", "welcome")
GOOD = {"suggestion": "unknown", "observation": "Two people adjust a cable.", "evidence_ms": [500, 2000], "needs_review": True}
STILLS = [b"\xff\xd8\xff-one", b"\xff\xd8\xff-two", b"\xff\xd8\xff-three"]
KEY = "test-secret-key"


@pytest.fixture(autouse=True)
def sandbox(monkeypatch):
    """Every test: no sockets, no waiting, a fake configuration."""
    opened = []

    def refuse(*args, **kwargs):
        opened.append(args)
        raise AssertionError("socket opened")

    for owner, name in ((socket.socket, "connect"), (socket.socket, "connect_ex"),
                        (socket, "create_connection"), (socket, "getaddrinfo")):
        monkeypatch.setattr(owner, name, refuse)
    monkeypatch.setattr(vision, "RETRY_DELAY", 0)
    monkeypatch.delenv("MC_OFFLINE", raising=False)
    monkeypatch.setenv("GEMINI_API_KEY", KEY)
    monkeypatch.setenv("GEMINI_MODEL", "test-model")
    yield
    assert not opened


class Fake:
    """Stands in for genai.Client: each outcome is a reply string or an exception."""

    def __init__(self, *outcomes):
        self.outcomes, self.calls, self.models = list(outcomes), [], self

    def generate_content(self, **kwargs):
        self.calls.append(kwargs)
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return type("Reply", (), {"text": outcome})()


def unavailable(fn):
    with pytest.raises(ApiError) as caught:
        fn()
    assert caught.value.code == "provider_unavailable"
    return caught.value


def status(code):
    return errors.APIError(code, {"error": {"message": f"bad key {KEY}"}})


def test_valid_reply():
    assert vision.validate(GOOD, VOCAB) == GOOD
    assert vision.validate(json.dumps(GOOD), VOCAB) == GOOD
    assert vision.validate({**GOOD, "suggestion": "repair", "observation": "  a  "}, VOCAB)["observation"] == "a"
    assert vision.validate({**GOOD, "observation": "x" * 180, "evidence_ms": [500, 2000, 3500]}, VOCAB)


@pytest.mark.parametrize("change", [
    {"suggestion": "dance"}, {"suggestion": None}, {"suggestion": ["repair"]}, {"suggestion": "Repair"},
    {"observation": ""}, {"observation": "   "}, {"observation": "x" * 181}, {"observation": "a\nb"},
    {"observation": "a\x00"}, {"observation": "a\n"}, {"observation": "\ud800"}, {"observation": "a\u202eb"},
    {"observation": "a\u2028b"}, {"observation": 5},
    {"evidence_ms": []}, {"evidence_ms": [2000, 500]}, {"evidence_ms": [500, 500]}, {"evidence_ms": [1000]},
    {"evidence_ms": [500.0]}, {"evidence_ms": [True]}, {"evidence_ms": ["500"]}, {"evidence_ms": 500},
    {"evidence_ms": (500,)},
    {"needs_review": False}, {"needs_review": 1}, {"needs_review": "true"},
    {"extra": 1},
])
def test_rejects_bad_fields(change):
    unavailable(lambda: vision.validate({**GOOD, **change}, VOCAB))


@pytest.mark.parametrize("raw", [
    "", "null", "[]", "not json", json.dumps(GOOD) + " x", json.dumps(GOOD) * 2,
    "```json\n" + json.dumps(GOOD) + "\n```",
    json.dumps(GOOD)[:-1] + ', "needs_review": true}',
    json.dumps(GOOD).replace("[500, 2000]", "[NaN]"),
    json.dumps({k: v for k, v in GOOD.items() if k != "observation"}),
    "[" * 100_000, None,
])
def test_rejects_bad_documents(raw):
    unavailable(lambda: vision.validate(raw, VOCAB))


@pytest.mark.parametrize("name,value", [
    ("MC_OFFLINE", "1"), ("MC_OFFLINE", "true"), ("MC_OFFLINE", "1 "), ("GEMINI_API_KEY", None), ("GEMINI_API_KEY", "  "),
    ("GEMINI_MODEL", None), ("GEMINI_MODEL", " "),
])
def test_disabled_sends_nothing(monkeypatch, name, value):
    monkeypatch.delenv(name) if value is None else monkeypatch.setenv(name, value)
    assert vision.configured() == (False, None)
    fake, asked = Fake(), []
    unavailable(lambda: vision.suggest(STILLS, VOCAB, lambda: asked.append(1), fake))
    assert not fake.calls and not asked
    unavailable(lambda: vision.suggest(STILLS, VOCAB, lambda: None))


def test_configured():
    assert vision.configured() == (True, "test-model")
    assert not config.offline()


def test_sends_only_instruction_vocabulary_and_stills_in_order():
    fake, order = Fake(json.dumps(GOOD)), []
    assert vision.suggest(STILLS, VOCAB, lambda: order.append(len(fake.calls)), fake) == GOOD
    assert order == [0]
    [call] = fake.calls
    assert set(call) == {"model", "contents", "config"} and call["model"] == "test-model"
    [content] = call["contents"]
    text, *images = content.parts
    assert text.text == "Activity IDs: repair, rehearsal, welcome"
    assert [(p.inline_data.data, p.inline_data.mime_type, p.inline_data.display_name) for p in images] == [
        (s, "image/jpeg", None) for s in STILLS]
    settings = call["config"]
    assert settings.system_instruction == vision.INSTRUCTION
    assert settings.response_mime_type == "application/json"
    assert settings.response_json_schema["properties"]["suggestion"]["enum"] == [*VOCAB, "unknown"]


@pytest.mark.parametrize("stills", [STILLS[:2], STILLS + STILLS[:1], [b"", b"a", b"b"], ["a", "b", "c"]])
def test_needs_three_stills(stills):
    fake = Fake()
    with pytest.raises(ApiError) as caught:
        vision.suggest(stills, VOCAB, lambda: None, fake)
    assert caught.value.code == "invalid_input" and not fake.calls


@pytest.mark.parametrize("failure", [
    status(429), status(500), status(503), httpx.ConnectError("x"), httpx.ReadTimeout("x"),
    httpx2.ConnectError("x"), httpx2.RemoteProtocolError("x"), TimeoutError(), ConnectionResetError(),
])
def test_one_retry_for_transient_failures(failure):
    fake, asked = Fake(failure, json.dumps(GOOD)), []
    assert vision.suggest(STILLS, VOCAB, lambda: asked.append(1), fake) == GOOD
    assert len(fake.calls) == len(asked) == 2

    fake = Fake(failure, failure, json.dumps(GOOD))
    unavailable(lambda: vision.suggest(STILLS, VOCAB, lambda: None, fake))
    assert len(fake.calls) == 2


@pytest.mark.parametrize("outcome", [
    status(400), status(401), status(403), status(404), RuntimeError(KEY), "not json", None,
    json.dumps({**GOOD, "needs_review": False}),
])
def test_no_retry_and_no_leak(outcome, caplog):
    fake = Fake(outcome, json.dumps(GOOD))
    error = unavailable(lambda: vision.suggest(STILLS, VOCAB, lambda: None, fake))
    assert len(fake.calls) == 1
    assert KEY not in error.message + str(error) + caplog.text
    assert error.__cause__ is None and (error.__context__ is None or error.__suppress_context__)


@pytest.mark.parametrize("allowed,sent", [(0, 0), (1, 1)])
def test_permission_is_checked_before_each_send(allowed, sent):
    revoked = ApiError("rights_blocked", "Permission withdrawn.")
    fake, asked = Fake(status(503), json.dumps(GOOD)), []

    def may_send():
        if len(asked) == allowed:
            raise revoked
        asked.append(1)

    with pytest.raises(ApiError) as caught:
        vision.suggest(STILLS, VOCAB, may_send, fake)
    assert caught.value is revoked and len(fake.calls) == sent


def real_sdk(monkeypatch, handler):
    """The real genai.Client with our options; only the HTTP transport is fake."""
    built, real = [], genai.Client

    def client(**kwargs):
        options = kwargs["http_options"]
        built.append(options)
        options.httpx_client = httpx2.Client(transport=httpx2.MockTransport(handler))
        return real(**kwargs)

    monkeypatch.setattr(genai, "Client", client)
    return built


def test_real_sdk_request(monkeypatch):
    for name in ("GOOGLE_GEMINI_BASE_URL", "GOOGLE_VERTEX_BASE_URL"):
        monkeypatch.setenv(name, "http://elsewhere.invalid")
    monkeypatch.setenv("GOOGLE_GENAI_USE_VERTEXAI", "true")
    monkeypatch.setenv("GOOGLE_API_KEY", "other-key")
    requests = []

    def handler(request):
        requests.append(request)
        return httpx2.Response(200, json={"candidates": [{"content": {"role": "model", "parts": [{"text": json.dumps(GOOD)}]}}]})

    built = real_sdk(monkeypatch, handler)
    assert vision.suggest(STILLS, VOCAB, lambda: None) == GOOD
    [request] = requests
    assert request.url.host == "generativelanguage.googleapis.com"
    assert request.url.path.endswith("/models/test-model:generateContent")
    assert request.headers["x-goog-api-key"] == KEY and KEY not in str(request.url)
    body = json.loads(request.content)
    assert set(body) == {"contents", "systemInstruction", "generationConfig"}
    assert len(body["contents"][0]["parts"]) == 4
    assert set(body["generationConfig"]) == {"responseMimeType", "responseJsonSchema"}
    assert built[0].timeout == vision.TIMEOUT_MS and built[0].retry_options.attempts == 1


@pytest.mark.parametrize("code,expected", [(503, 2), (429, 2), (400, 1)])
def test_real_sdk_adds_no_retries(monkeypatch, code, expected):
    requests = []

    def handler(request):
        requests.append(request)
        return httpx2.Response(code, json={"error": {"code": code, "message": KEY}})

    real_sdk(monkeypatch, handler)
    error = unavailable(lambda: vision.suggest(STILLS, VOCAB, lambda: None))
    assert len(requests) == expected and KEY not in error.message


def test_real_sdk_timeout_retries_once(monkeypatch):
    requests = []

    def handler(request):
        requests.append(request)
        raise httpx2.ReadTimeout("slow", request=request)

    real_sdk(monkeypatch, handler)
    unavailable(lambda: vision.suggest(STILLS, VOCAB, lambda: None))
    assert len(requests) == 2


def test_import_does_not_load_the_sdk():
    code = "import sys, api.vision; api.vision.configured(); sys.exit('google.genai' in sys.modules)"
    assert subprocess.run([sys.executable, "-c", code], cwd=config.REPO).returncode == 0
