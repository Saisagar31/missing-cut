"""Import, playback, export and download. Rights are read from the database on every request."""
import hashlib
import json
import os
import re
import uuid
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, Request, Response
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import UploadFile
from starlette.formparsers import MultiPartException, MultiPartParser
from starlette.requests import ClientDisconnect

from . import config, exports, jobs, media, models, store
from .errors import ApiError

router = APIRouter()
PROJECT = "/api/projects/{project_id}"
FIELDS = {"base_version", "request_id", "file", "title", "source_order", "start_ms", "local_approved"}
EXTENSIONS = (".mp4", ".mov", ".webm")
FORM_OVERHEAD = 64 * 1024
TYPES = {".mp4": "video/mp4", ".jpg": "image/jpeg", ".json": "application/json"}


# ---- import ----

async def _read_form(request: Request) -> dict:
    """Parse the upload, counting bytes as they arrive. The parser spools to a temp file the OS
    deletes on close, so every failure below leaves nothing behind."""
    if not request.headers.get("content-type", "").lower().startswith("multipart/form-data"):
        raise ApiError("invalid_input", "Send the clip as a multipart form.")

    async def capped():
        total = 0
        async for chunk in request.stream():
            total += len(chunk)
            if total > media.MAX_BYTES + FORM_OVERHEAD:
                raise ApiError("too_large", "This file is over the 250 MiB limit. Export a shorter clip.")
            yield chunk

    try:
        form = await MultiPartParser(request.headers, capped(), max_files=1, max_fields=len(FIELDS) - 1,
                                     max_part_size=4096).parse()
    except MultiPartException:
        raise ApiError("invalid_input", "The upload form could not be read.") from None
    except ClientDisconnect:
        raise ApiError("invalid_input", "The upload stopped before it finished.") from None
    items = form.multi_items()
    fields = dict(items)
    if len(items) != len(FIELDS) or set(fields) != FIELDS or not isinstance(fields["file"], UploadFile) \
            or any(isinstance(v, UploadFile) for k, v in items if k != "file"):
        await form.close()
        raise ApiError("invalid_input", "Send exactly these fields: " + ", ".join(sorted(FIELDS)) + ".")
    return fields


def _whole(fields: dict, name: str, low: int, high: int) -> int:
    if not re.fullmatch(r"[0-9]{1,9}", fields[name]) or not low <= int(fields[name]) <= high:
        raise ApiError("invalid_input", f"{name} must be a whole number from {low} to {high}.")
    return int(fields[name])


def _import(project_id: str, fields: dict) -> dict:
    upload = fields["file"]
    if fields["local_approved"] != "true":
        raise ApiError("rights_blocked", "Confirm you have permission to review this clip on this computer.")
    base_version = _whole(fields, "base_version", 1, 999_999_999)
    source_order = _whole(fields, "source_order", 1, 1_000_000)
    start_ms = _whole(fields, "start_ms", 0, media.MAX_SECONDS * 1000)
    request_id, title = fields["request_id"], fields["title"].strip()
    if not 1 <= len(request_id) <= 100:
        raise ApiError("invalid_input", "request_id must be 1 to 100 characters.")
    if not 1 <= len(title) <= 100:
        raise ApiError("invalid_input", "Give the clip a title of 1 to 100 characters.")
    extension = os.path.splitext(upload.filename or "")[1].lower()
    kind = (upload.content_type or "application/octet-stream").lower()
    if extension not in EXTENSIONS or not (kind.startswith("video/") or kind == "application/octet-stream"):
        raise ApiError("unsupported_media", "Use an .mp4, .mov or .webm video.")

    part = config.runtime() / "uploads" / uuid.uuid4().hex
    part.parent.mkdir(parents=True, exist_ok=True)
    made = {}
    try:
        digest, size = hashlib.sha256(), 0
        with part.open("xb") as out:
            while chunk := upload.file.read(1024 * 1024):
                digest.update(chunk)
                size += len(chunk)
                out.write(chunk)
        if not size:
            raise ApiError("unsupported_media", "This file is empty.")
        if size > media.MAX_BYTES:
            raise ApiError("too_large", "This file is over the 250 MiB limit. Export a shorter clip.")

        def create(conn):
            clip_id = store.add_clip(conn, project_id, title, source_order, "recording", 0)
            made["file"] = config.original_dir(project_id, clip_id) / (part.name + extension)
            made["file"].parent.mkdir(parents=True, exist_ok=True)
            os.replace(part, made["file"])
            made["job"] = store.add_job(conn, project_id, "media", clip_id=clip_id, payload={
                "clip_id": clip_id, "start_ms": start_ms, "file": made["file"].name})
            return store.load_job(conn, project_id, made["job"]), True

        try:
            _, body = store.mutate(project_id, request_id, base_version, {
                "method": "POST", "resource": f"/api/projects/{project_id}/clips", "digest": digest.hexdigest(),
                "payload": {"base_version": base_version, "title": title, "source_order": source_order,
                            "start_ms": start_ms, "local_approved": True, "extension": extension},
            }, create, status=202)
        except BaseException:
            if "file" in made:  # rolled back after the move; only this file, the clip ID may already be reused
                made["file"].unlink(missing_ok=True)
            raise
    finally:
        part.unlink(missing_ok=True)
    if "job" in made:  # absent on a replay
        jobs.submit(made["job"])
    return body


@router.post(PROJECT + "/clips", status_code=202)
async def import_clip(project_id: str, request: Request):
    fields = await _read_form(request)
    try:
        return await run_in_threadpool(_import, project_id, fields)
    finally:
        await fields["file"].close()


def _media_job(job_id: str, project_id: str, payload: dict, cancel) -> None:
    clip_id = payload["clip_id"]

    def guard(conn):
        if cancel.is_set() or store.load_clip(conn, project_id, clip_id)["status"] != "processing":
            raise media.Cancelled()

    try:
        with store.connect() as conn:
            guard(conn)
        result = media.normalise(config.original_dir(project_id, clip_id) / payload["file"], payload["start_ms"],
                                 config.clip_dir(project_id, clip_id, "any").parent, cancel)

        def ready(conn):
            guard(conn)
            store.update_clip(conn, project_id, clip_id, status="ready", reason=None, **result)
            if not store.set_job(conn, job_id, "done", "Ready to review."):
                raise media.Cancelled()

        store.system_change(project_id, ready)
    except media.Cancelled:
        jobs.discard_clip(project_id, clip_id)
        raise
    except Exception as error:
        code, message = jobs.explain(error)

        def failed(conn):
            guard(conn)
            store.update_clip(conn, project_id, clip_id, status="failed", reason=message)
            store.set_job(conn, job_id, "failed", message, code)

        jobs.discard_clip(project_id, clip_id)
        store.system_change(project_id, failed)


# ---- playback ----

def _serve(path: Path, request: Request, headers: dict | None = None) -> Response:
    """Whole file or one byte range. Bytes are read before replying, so no handle outlives the check
    and Windows can delete the file straight after a withdrawal.
    # shortcut: holds the reply in memory, stream it if exports grow past about 100 MB
    """
    headers = {"Cache-Control": "no-store", "Accept-Ranges": "bytes", "X-Content-Type-Options": "nosniff",
               **(headers or {})}
    try:
        with path.open("rb") as f:
            size = os.fstat(f.fileno()).st_size
            asked = re.fullmatch(r"bytes=([0-9]{0,15})-([0-9]{0,15})", request.headers.get("range", "").strip())
            first, last = asked.groups() if asked else ("", "")
            if not (first or last) or (first and last and int(last) < int(first)):
                # Absent, malformed or multiple ranges: the whole file is a valid answer.
                return Response(f.read(), media_type=TYPES[path.suffix], headers=headers)
            start = int(first) if first else max(size - int(last), 0)
            end = min(int(last), size - 1) if first and last else size - 1
            if start > end:
                error = {"error": {"code": "invalid_input", "message": "That part of the file does not exist."}}
                return Response(json.dumps(error), 416, {**headers, "Content-Range": f"bytes */{size}"},
                                "application/json")
            f.seek(start)
            return Response(f.read(end - start + 1), 206, {**headers, "Content-Range": f"bytes {start}-{end}/{size}"},
                            TYPES[path.suffix])
    except OSError:
        raise ApiError("not_found", "That file is no longer available.") from None


@router.get(PROJECT + "/clips/{clip_id}/media/{version}/{asset}")
def clip_media(project_id: str, clip_id: str, version: str, asset: str, request: Request):
    if asset not in media.ASSETS:
        raise ApiError("not_found", "There is no such file.")
    with store.connect() as conn:
        clip = store.load_clip(conn, project_id, clip_id)
    if clip["status"] == "withdrawn" or not clip["rights"]["local"]:
        raise ApiError("rights_blocked", "This shot was withdrawn and can no longer be played.")
    if clip["status"] != "ready" or version != clip["media_version"]:
        raise ApiError("not_found", "That version of the shot is not available. Refresh the project.")
    return _serve(config.clip_dir(project_id, clip_id, version) / asset, request)


@router.get("/api/practice/{name}")
def practice(name: str, request: Request):
    if name not in ("01.mp4", "02.mp4", "03.mp4"):
        raise ApiError("not_found", "There is no such practice clip.")
    path = config.runtime() / "practice" / name
    if not path.is_file():
        raise ApiError("sample_unavailable", "Practice clips are not prepared. Run scripts/prepare_demo.py --set all.")
    return _serve(path, request)


# ---- export ----

class ExportCreate(models.Mutation):
    revision_id: models.Id
    format: Literal["edl", "mp4"]
    audience: Literal["local", "public"]


def _authorised(conn, project_id: str, revision_id: str, audience: str) -> tuple[dict, dict]:
    """(project, revision) if this cut may leave the app right now. Every export step calls this."""
    project = store.load_project(conn, project_id)
    revision = next((r for r in project["revisions"] if r["id"] == revision_id), None)
    if revision is None:
        raise ApiError("not_approved", "Approve the current cut before exporting it.")
    clips = {clip["id"]: clip for clip in project["clips"]}
    chosen = [clips[i] for i in revision["clip_ids"]]
    for clip in chosen:
        if clip["status"] == "withdrawn" or not clip["rights"]["local"]:
            raise ApiError("rights_blocked", f"{clip['id']} was withdrawn. Replace it, then approve the new cut.")
    if not revision_id == project["head_id"] == project["approved_revision_id"]:
        raise ApiError("not_approved", "Approve the current cut before exporting it.")
    if revision["blocked_ids"] or any(revision["media_versions"][c["id"]] != c["media_version"] for c in chosen):
        raise ApiError("not_approved", "A shot changed since this cut was approved. Review and approve it again.")
    private = [clip["id"] for clip in chosen if not clip["rights"]["public"]]
    if audience == "public" and private:
        raise ApiError("rights_blocked", "Not cleared for public use: " + ", ".join(private) + ".")
    return project, revision


@router.post(PROJECT + "/exports", status_code=202)
def export(project_id: str, body: ExportCreate):
    made = []

    def create(conn):
        _authorised(conn, project_id, body.revision_id, body.audience)
        made.append(store.add_job(conn, project_id, body.format, revision_id=body.revision_id,
                                  payload={"revision_id": body.revision_id, "audience": body.audience}))
        return store.load_job(conn, project_id, made[0]), False

    _, job = store.mutate(project_id, body.request_id, body.base_version, {
        "method": "POST", "resource": f"/api/projects/{project_id}/exports",
        "payload": body.model_dump(exclude={"request_id"})}, create, status=202)
    if made:
        jobs.submit(made[0])
    return job


def _export_job(kind: str):
    def handle(job_id: str, project_id: str, payload: dict, cancel) -> None:
        allowed = (project_id, payload["revision_id"], payload["audience"])
        dest = config.export_path(project_id, job_id, kind)
        try:
            with store.connect() as conn:
                project, revision = _authorised(conn, *allowed)
            proxies = []
            for clip_id in revision["clip_ids"]:
                version = revision["media_versions"][clip_id]
                proxies.append(config.clip_dir(project_id, clip_id, version) / "proxy.mp4")
                try:
                    with proxies[-1].open("rb") as f:
                        same = hashlib.file_digest(f, "sha256").hexdigest()[:16] == version
                except OSError:
                    same = False
                if not same:
                    raise ApiError("unsupported_media", f"The video for {clip_id} is missing or damaged. Import it again.")
            if kind == "mp4":
                exports.render(proxies, dest, cancel)
            else:
                dest.parent.mkdir(parents=True, exist_ok=True)
                # Nobody can fetch it before the job is done, so a plain write is enough.
                dest.write_text(json.dumps(exports.build_edl(project, revision), indent=2), encoding="utf-8")

            def done(conn):
                _authorised(conn, *allowed)
                if cancel.is_set() or not store.set_job(conn, job_id, "done", "Ready to download."):
                    raise media.Cancelled()

            store.system_change(project_id, done, bump=False)
        except BaseException:
            jobs.delete(dest)
            raise
    return handle


@router.get(PROJECT + "/jobs/{job_id}/download")
def download(project_id: str, job_id: str, request: Request):
    with store.connect() as conn:
        job = store.load_job(conn, project_id, job_id)
        if job["type"] not in ("edl", "mp4"):
            raise ApiError("not_found", "That job has no download.")
        _authorised(conn, project_id, job["revision_id"], store.job_payload(conn, job_id)[1]["audience"])
    if job["status"] != "done":
        raise ApiError("not_approved", "This export is not available. Export the approved cut again.")
    path = config.export_path(project_id, job_id, job["type"])
    return _serve(path, request, {"Content-Disposition": f'attachment; filename="missing-cut-{job_id}{path.suffix}"'})


jobs.register("media", _media_job)
jobs.register("edl", _export_job("edl"))
jobs.register("mp4", _export_job("mp4"))
