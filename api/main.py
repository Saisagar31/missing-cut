"""The local service: request checks, project state and decision routes."""
import hashlib
import json
import logging
import re
import shutil
import traceback
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated

from fastapi import FastAPI, Query
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import MutableHeaders
from starlette.exceptions import HTTPException

from api import config, engine, jobs, models, routes_media, routes_static, routes_vision, store
from api.errors import ApiError
from api.media import ASSETS

log = logging.getLogger("missing_cut")
HOST = re.compile(r"(127\.0\.0\.1|localhost)(:\d{1,5})?")
DEV_ORIGINS = {"http://127.0.0.1:5173", "http://localhost:5173"}
MAX_JSON = 1024 * 1024


@asynccontextmanager
async def _lifespan(_app):
    store.init()
    jobs.start()
    yield
    await run_in_threadpool(jobs.stop)  # it waits for workers, so it must not hold the event loop


# The interactive docs load scripts from a CDN, so they stay off.
app = FastAPI(lifespan=_lifespan, docs_url=None, redoc_url=None, openapi_url=None, redirect_slashes=False)


# --- request checks and errors ---------------------------------------------

class Guard:
    """Loopback hosts and known origins only. Also the last stop for unexpected errors."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        started, received = False, 0
        # The import route counts its own, larger, multipart body.
        capped = not (scope["method"] == "POST" and scope["path"].endswith("/clips"))

        async def guarded_receive():
            nonlocal received
            message = await receive()
            received += len(message.get("body", b""))
            if capped and received > MAX_JSON:
                raise HTTPException(413)
            return message

        async def guarded_send(message):
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
                headers = MutableHeaders(scope=message)
                headers["X-Content-Type-Options"] = "nosniff"
                headers["X-Frame-Options"] = "DENY"
                headers["Content-Security-Policy"] = "frame-ancestors 'none'"
                if scope["path"].startswith("/api/"):
                    headers.setdefault("Cache-Control", "no-store")
            await send(message)

        try:
            refused = _refuse(scope)
            await (_error(refused) if refused else self.app)(scope, guarded_receive, guarded_send)
        except Exception as error:
            # File name and line only: messages and tracebacks can hold local paths.
            last = traceback.extract_tb(error.__traceback__)[-1]
            log.error("%s at %s:%s", type(error).__name__, Path(last.filename).name, last.lineno)
            if not started:  # otherwise the server drops the half-sent response
                await _error(ApiError("internal", "Something went wrong on this computer. Try again."))(
                    scope, receive, guarded_send)


def _refuse(scope) -> ApiError | None:
    headers = [(k.decode("latin-1"), v.decode("latin-1").lower()) for k, v in scope["headers"]]
    hosts = [v for k, v in headers if k == "host"]
    if len(hosts) != 1 or not HOST.fullmatch(hosts[0]):
        return ApiError("origin_blocked", "Open the app at http://127.0.0.1:8000.")
    if scope["method"] in ("GET", "HEAD", "OPTIONS"):
        return None
    if any(v not in DEV_ORIGINS | {f"http://{hosts[0]}"} for k, v in headers if k == "origin"):
        return ApiError("origin_blocked", "Another website tried to change this project. Use the app's own page.")
    return None


app.add_middleware(Guard)


def _error(error: ApiError) -> JSONResponse:
    return JSONResponse(error.body(), error.status)


@app.exception_handler(ApiError)
def _on_api_error(_request, error: ApiError):
    return _error(error)


@app.exception_handler(HTTPException)
def _on_http_error(_request, error: HTTPException):
    if error.status_code == 404:
        return _error(ApiError("not_found", "Nothing was found at this address."))
    if error.status_code == 413:
        return _error(ApiError("too_large", "This request is too large."))
    if error.status_code == 405:
        body = {"error": {"code": "method_not_allowed", "message": "This address does not accept that action."}}
        return JSONResponse(body, 405, headers=error.headers)
    return _error(ApiError("invalid_input", "The request could not be read. Check it and try again."))


@app.exception_handler(RequestValidationError)
def _on_invalid(_request, error: RequestValidationError):
    first = error.errors()[0]
    where = [str(part) for part in first["loc"][1:]]
    if first["type"] == "extra_forbidden":  # the last part is the client's own text
        where, message = where[:-1], "Remove the field that is not part of this request."
    elif first["type"] == "union_tag_invalid":  # pydantic quotes the bad value here
        message = "Choose swap, lock, unlock or undo."
    else:
        message = first["msg"].removeprefix("Value error, ")
    return _error(ApiError("invalid_input", ": ".join(filter(None, [".".join(where), message]))))


# --- helpers ---------------------------------------------------------------

def _fingerprint(resource: str, body: models.Creation, method: str = "POST") -> dict:
    return {"method": method, "resource": resource, "payload": body.model_dump(mode="json", exclude_unset=True)}


def _mutate(project_id: str, resource: str, body: models.Mutation, fn, status=200, method="POST") -> JSONResponse:
    status, result = store.mutate(project_id, body.request_id, body.base_version,
                                  _fingerprint(f"/api/projects/{project_id}{resource}", body, method), fn, status)
    return JSONResponse(result, status)


def _revision(project: dict, revision_id: str | None) -> dict | None:
    return next((r for r in project["revisions"] if r["id"] == revision_id), None)


def _playable(project: dict, revision: dict | None) -> dict:
    if revision is None:
        raise ApiError("invalid_choice", "There is no cut yet. Make a first draft.")
    if revision["blocked_ids"]:
        withdrawn = any(c["id"] in revision["blocked_ids"] and not c["rights"]["local"] for c in project["clips"])
        raise ApiError("rights_blocked" if withdrawn else "invalid_choice",
                       "This cut uses a shot that is no longer available. Release its lock and make a new draft.")
    return revision


def _save(conn, project: dict, stopped: list, clip_ids, locks, type, **action):
    """An ordinary edit: the head becomes the undo target if it can still be played."""
    head = _revision(project, project["head_id"])
    if head and not head["blocked_ids"]:
        store.push_undo(conn, project["id"], head["id"])
    if type in ("lock", "unlock"):
        versions = head["media_versions"]
    else:
        versions = {c["id"]: c["media_version"] for c in project["clips"] if c["id"] in clip_ids}
    store.add_revision(conn, project["id"], clip_ids, locks, versions, type, **action)
    stopped += store.invalidate(conn, project["id"])
    return None, True


# --- projects --------------------------------------------------------------

@app.get("/api/health")
def health():
    return {"ok": True}


@app.get("/api/projects")
def list_projects():
    with store.connect() as conn:
        return {"items": store.list_projects(conn)}


@app.post("/api/projects")
def create_project(body: models.ProjectCreate):
    status, project = store.create_project(
        body.request_id, _fingerprint("/api/projects", body), body.name, body.priorities)
    return JSONResponse(project, status)


@app.get("/api/projects/{project_id}")
def get_project(project_id: str):
    with store.connect() as conn:
        return JSONResponse(store.load_project(conn, project_id))


@app.patch("/api/projects/{project_id}")
def patch_project(project_id: str, body: models.ProjectPatch):
    stopped = []

    def change(conn):
        if "name" in body.model_fields_set:
            conn.execute("UPDATE project SET name=? WHERE id=?", (body.name, project_id))
        if "priorities" not in body.model_fields_set:
            return None, False
        conn.execute("UPDATE project SET priorities=? WHERE id=?", (json.dumps(body.priorities), project_id))
        stopped.extend(store.invalidate(conn, project_id))
        return None, True

    response = _mutate(project_id, "", body, change, method="PATCH")
    jobs.cancel(stopped)
    return response


# --- samples ---------------------------------------------------------------

GUIDED_PROPOSAL = {
    "suggestion": "unknown", "observation": "Two people adjust a cable on a projector.",
    "evidence_ms": [500, 2000, 3500], "needs_review": True,
    "source": "saved", "model_id": None, "prompt_version": "precomputed-example-1"}


def _read_pack(key: str, fixture: dict) -> tuple[str, dict]:
    """(media_kind, {clip_id: (folder, entry)}) after checking every file, or sample_unavailable."""
    root = config.runtime() / "samples"
    try:
        pack = json.loads((root / "manifest.json").read_text("utf-8"))["packs"][key]
        found = {}
        for clip in fixture["clips"]:
            entry = pack["clips"][clip["id"]]
            folder = root / key / clip["id"] / entry["media_version"]
            digest = hashlib.sha256((folder / "proxy.mp4").read_bytes()).hexdigest()
            if (digest[:16] != entry["media_version"] or entry["frame_count"] != 120
                    or not all((folder / name).stat().st_size for name in ASSETS)):
                raise ValueError("sample does not match its manifest")
            if pack["media_kind"] == "recording" and engine.quality(entry["ratings"]) is None:
                raise ValueError("real footage needs its own ratings")
            found[clip["id"]] = folder, entry
        return pack["media_kind"], found
    except (OSError, ValueError, KeyError, TypeError, ApiError):
        raise ApiError("sample_unavailable",
                       "The sample footage is missing or incomplete. Run scripts/prepare_demo.py, then try again.") from None


@app.post("/api/samples")
def create_sample(body: models.SampleCreate):
    guided = body.mode == "guided"
    fixture = json.loads((config.REPO / "fixtures" / f"{body.key}.json").read_text("utf-8"))
    media_folder = None

    def fill(conn, project_id):
        nonlocal media_folder
        media_kind, found = _read_pack(body.key, fixture)
        if guided and media_kind == "recording":  # its saved observation and organiser note describe the drawing
            raise ApiError("sample_unavailable", "Guided mode works only with the illustrated festival. Open the reviewed sample.")
        media_folder = config.clip_dir(project_id, "any", "any").parents[1]
        recorded = media_kind == "recording"  # fixture scores describe the drawings, never real footage
        basis = "Ratings supplied by the operator, activity from the shot list" if recorded else "Prepared sample label"
        for clip in fixture["clips"]:
            clip_id, (folder, entry) = clip["id"], found[clip["id"]]
            unconfirmed = guided and clip_id == "C01"
            store.add_clip(conn, project_id, "Projector setup" if unconfirmed else clip["title"],
                           clip["source_order"], media_kind, entry["first_frame"], clip_id=clip_id)
            store.update_clip(conn, project_id, clip_id, status="ready", media_version=entry["media_version"],
                              frame_count=entry["frame_count"], confirmed_title=clip["title"])
            store.set_ratings(conn, project_id, clip_id, (entry if recorded else clip)["ratings"])
            if unconfirmed:
                store.add_review(conn, project_id, clip_id, proposal=GUIDED_PROPOSAL,
                                 organiser_note="They restored the signal before doors opened.")
            else:
                store.add_review(conn, project_id, clip_id, status="confirmed", confirmed_tags=clip["confirmed_tags"],
                                 basis=basis)
            shutil.copytree(folder, config.clip_dir(project_id, clip_id, entry["media_version"]))

    name = ("Campus festival" if body.key == "fest" else "Theatre rehearsal") + (" (guided)" if guided else "")
    try:
        status, project = store.create_project(
            body.request_id, _fingerprint("/api/samples", body), name, fixture["priorities"], fill)
    except BaseException:
        if media_folder:
            shutil.rmtree(media_folder, ignore_errors=True)
        raise
    return JSONResponse(project, status)


# --- clips -----------------------------------------------------------------

@app.patch("/api/projects/{project_id}/clips/{clip_id}")
def patch_clip(project_id: str, clip_id: str, body: models.ClipPatch):
    sent = body.model_fields_set
    withdrawing = "rights" in sent and not body.rights.local
    stopped = []

    def change(conn):
        clip = store.load_clip(conn, project_id, clip_id)
        if clip["status"] == "withdrawn" and not withdrawing:
            raise ApiError("rights_blocked", "This shot was withdrawn. Import it again with fresh permission to use it.")
        if withdrawing:  # anything else in the request would be erased by the withdrawal
            stopped.extend(store.withdraw_clip(conn, project_id, clip_id))
            store.audit(conn, project_id, clip_id, "withdrawn", {"local": False, "external": False, "public": False})
        else:
            if "source_order" in sent:
                store.update_clip(conn, project_id, clip_id, source_order=body.source_order)
            if "note" in sent:
                store.update_clip(conn, project_id, clip_id, note=body.note)
            if "ratings" in sent:
                store.set_ratings(conn, project_id, clip_id, body.ratings and body.ratings.model_dump())
            if "review" in sent:
                store.add_review(conn, project_id, clip_id, **body.review.model_dump())
            if "rights" in sent:
                store.update_clip(conn, project_id, clip_id, right_external=body.rights.external,
                                  right_public=body.rights.public)
                store.audit(conn, project_id, clip_id, "rights", body.rights.model_dump())
                if not body.rights.external:
                    stopped.extend(store.cancel_clip_jobs(conn, project_id, clip_id, ("analysis",)))
        decided = bool(sent & {"source_order", "ratings", "review", "rights"})
        if decided:
            stopped.extend(store.invalidate(conn, project_id))
        return None, decided

    response = _mutate(project_id, f"/clips/{clip_id}", body, change, method="PATCH")
    jobs.cancel(stopped)
    if withdrawing:  # also on a retry, in case the first attempt stopped between commit and purge
        store.scrub()
        jobs.purge_clip(project_id, clip_id)
    return response


@app.get("/api/projects/{project_id}/clips/{clip_id}/reviews")
def get_reviews(project_id: str, clip_id: str):
    with store.connect() as conn:
        return {"items": store.review_history(conn, project_id, clip_id)}


# --- decisions -------------------------------------------------------------

@app.post("/api/projects/{project_id}/draft")
def create_draft(project_id: str, body: models.DraftCreate):
    stopped = []

    def change(conn):
        project = store.load_project(conn, project_id)
        head = _revision(project, project["head_id"])
        locks = set(head["locks"]) if head else set()
        # After a withdrawal the client may keep just the locks that still work.
        if set(body.locked_ids) not in (locks, locks - set(head["blocked_ids"] if head else ())):
            raise ApiError("invalid_choice", "The locked shots do not match the current cut. Refresh and try again.")
        ids = engine.draft(project["clips"], body.locked_ids)
        return _save(conn, project, stopped, ids, body.locked_ids, "draft")

    response = _mutate(project_id, "/draft", body, change, 201)
    jobs.cancel(stopped)
    return response


@app.get("/api/projects/{project_id}/options")
def get_options(project_id: str, incoming: Annotated[str, Query(alias="in", min_length=1, max_length=100)]):
    with store.connect() as conn:
        project = store.load_project(conn, project_id)
    head = _playable(project, _revision(project, project["head_id"]))
    options = engine.compare(project["clips"], project["priorities"], head["clip_ids"], head["locks"], incoming)
    return {"state_version": project["state_version"], "head_id": head["id"], "incoming": incoming, "options": options}


@app.post("/api/projects/{project_id}/revisions")
def create_revision(project_id: str, body: models.RevisionCreate):
    stopped = []

    def change(conn):
        project = store.load_project(conn, project_id)
        head = _revision(project, project["head_id"])
        if body.operation == "undo":
            return _undo(conn, project, stopped)
        if body.operation == "swap":
            _playable(project, head)
            options = engine.compare(project["clips"], project["priorities"], head["clip_ids"], head["locks"], body.incoming)
            chosen = next((o for o in options if o["outgoing"] == body.outgoing), None)
            if chosen is None:
                raise ApiError("invalid_choice", "Choose an unlocked shot from the current cut to remove.")
            return _save(conn, project, stopped, chosen["clip_ids"], head["locks"], "swap",
                         **{"in": body.incoming, "out": body.outgoing})
        if head is None:
            _playable(project, head)
        locks, clip_id = set(head["locks"]), body.clip_id
        # Unlocking stays possible for an unavailable shot, or the cut could never be redrafted.
        allowed = locks if body.operation == "unlock" else set(head["clip_ids"]) - locks - set(head["blocked_ids"])
        if clip_id not in allowed:
            raise ApiError("invalid_choice", f"This shot cannot be {body.operation}ed in the current cut.")
        return _save(conn, project, stopped, head["clip_ids"], locks ^ {clip_id}, body.operation, clip_id=clip_id)

    response = _mutate(project_id, "/revisions", body, change, 201)
    jobs.cancel(stopped)
    return response


def _undo(conn, project: dict, stopped: list):
    target_id = store.pop_undo(conn, project["id"])
    if target_id is None:
        raise ApiError("invalid_choice", "There is nothing to undo.")
    target = _playable(project, _revision(project, target_id))
    store.add_revision(conn, project["id"], target["clip_ids"], target["locks"], target["media_versions"],
                       "undo", restored_id=target_id)
    stopped += store.invalidate(conn, project["id"])
    return None, True


@app.post("/api/projects/{project_id}/approve")
def approve(project_id: str, body: models.Approve):
    def change(conn):
        project = store.load_project(conn, project_id)
        if body.revision_id != project["head_id"]:
            raise ApiError("invalid_choice", "Only the current cut can be approved. Refresh and try again.")
        _playable(project, _revision(project, body.revision_id))
        conn.execute("UPDATE project SET approved_revision_id=? WHERE id=?", (body.revision_id, project_id))
        return None, True

    return _mutate(project_id, "/approve", body, change)


@app.get("/api/projects/{project_id}/jobs/{job_id}")
def get_job(project_id: str, job_id: str):
    with store.connect() as conn:
        return store.load_job(conn, project_id, job_id)


app.include_router(routes_media.router)
app.include_router(routes_vision.router)
app.include_router(routes_static.router)
