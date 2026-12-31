"""One bounded worker pool. The database row is the truth; an event only asks running work to stop."""
import logging
import shutil
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor, wait
from pathlib import Path

from . import config, store
from .errors import ApiError
from .media import Cancelled

WORKERS = 2
log = logging.getLogger("missing_cut.jobs")

_lock = threading.Lock()
_pool: ThreadPoolExecutor | None = None
_active: dict[str, tuple[threading.Event, Future]] = {}  # queued or running in this process
_handlers = {}


def register(type, handler) -> None:
    _handlers[type] = handler


def start() -> None:
    global _pool
    _recover()
    with _lock:
        _pool = ThreadPoolExecutor(WORKERS, thread_name_prefix="job")


def stop() -> None:
    """Interrupted rows stay queued/running on disk, so the next start() reports them."""
    global _pool
    with _lock:
        pool, _pool = _pool, None
        for event, _ in _active.values():
            event.set()
    if pool:
        pool.shutdown(wait=True, cancel_futures=True)
    _active.clear()


def submit(job_id: str) -> None:
    with _lock:
        if _pool is None:
            raise RuntimeError("jobs.start() has not run")
        event = threading.Event()
        # _run needs _lock to finish, so the entry exists before it can be removed.
        _active[job_id] = (event, _pool.submit(_run, job_id, event))


def cancel(job_ids) -> None:
    with _lock:
        for job_id in job_ids:
            if job_id in _active:
                _active[job_id][0].set()


def finish(project_id: str, job_id: str, status: str, message: str = "", error_code: str | None = None) -> bool:
    """Set a status in its own transaction. False when the job had already ended."""
    result = []
    store.system_change(
        project_id, lambda conn: result.append(store.set_job(conn, job_id, status, message, error_code)), bump=False)
    return result[0]


def explain(error: Exception) -> tuple[str, str]:
    """(code, message) that is safe to show and store."""
    if isinstance(error, ApiError):
        return error.code, error.message
    return "internal", "Something went wrong on this computer. Try again."


def _run(job_id: str, event: threading.Event) -> None:
    project_id = None
    try:
        with store.connect() as conn:
            project_id, payload = store.job_payload(conn, job_id)
            kind = store.load_job(conn, project_id, job_id)["type"]
        if event.is_set():
            raise Cancelled()
        if finish(project_id, job_id, "running", "Working on it."):
            _handlers[kind](job_id, project_id, payload, event)
            finish(project_id, job_id, "done", "Finished.")  # no change if the handler already ended it
    except Cancelled:
        if _pool is not None and project_id:  # on shutdown leave the row for _recover()
            finish(project_id, job_id, "cancelled", "Stopped because the project changed.")
    except Exception as error:
        code, message = explain(error)
        if code == "internal":
            log.error("job %s failed: %s", job_id, type(error).__name__)  # no traceback: it quotes local paths
        if project_id:
            finish(project_id, job_id, "failed", message, code)
    finally:
        with _lock:
            _active.pop(job_id, None)


def delete(*paths: Path) -> bool:
    """Remove files or folders. Windows refuses while a player or FFmpeg holds one open, so retry."""
    for attempt in range(20):
        for path in paths:
            if path.is_dir():
                shutil.rmtree(path, ignore_errors=True)
            else:
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    pass
        if not any(path.exists() for path in paths):
            return True
        time.sleep(0.1)
    log.warning("some withdrawn or failed files are still open; they are removed at the next start")
    return False


def _clip_files(project_id: str, clip_id: str) -> list[Path]:
    return [config.clip_dir(project_id, clip_id, "any").parent, config.original_dir(project_id, clip_id)]


def discard_clip(project_id: str, clip_id: str) -> bool:
    return delete(*_clip_files(project_id, clip_id))


def purge_clip(project_id: str, clip_id: str) -> None:
    with store.connect() as conn:
        revisions = {r["id"] for r in store.load_project(conn, project_id)["revisions"] if clip_id in r["clip_ids"]}

    def uses_clip(conn, job_id: str) -> bool:
        try:
            job = store.load_job(conn, project_id, job_id)
        except ApiError:
            return False  # another project's job
        return job["clip_id"] == clip_id or job["revision_id"] in revisions

    with _lock:
        active = dict(_active)
    with store.connect() as conn:
        stopped = [job_id for job_id in active if uses_clip(conn, job_id)]
        # An AI call can hang for a long time, holds no file open, and re-checks rights before it stores anything.
        writers = [job_id for job_id in stopped if store.load_job(conn, project_id, job_id)["type"] != "analysis"]
    cancel(stopped)
    wait([active[job_id][1] for job_id in writers], timeout=10)  # let FFmpeg let go of the files

    folder = config.export_path(project_id, "any", "edl").parent
    with store.connect() as conn:
        exports = [f for f in folder.glob("*.*") if f.is_file() and uses_clip(conn, f.stem)]
    delete(*_clip_files(project_id, clip_id), *exports)


def _recover() -> None:
    """Nothing is running yet: fail what a previous process left behind and finish its deletions."""
    root = config.runtime()
    for pattern in ("uploads/*", "exports/*/.render-*", "media/*/*/.tmp-*"):
        delete(*root.glob(pattern))

    with store.connect() as conn:
        left = [(store.job_payload(conn, job_id)[0], job_id) for job_id in store.interrupted_jobs(conn)]
    for project_id, job_id in left:
        with store.connect() as conn:
            job = store.load_job(conn, project_id, job_id)
        importing = job["type"] == "media"

        def fail(conn):
            message = "The app closed before this finished. "
            message += "Import the file again." if importing else "Start it again."
            store.set_job(conn, job_id, "failed", message, "interrupted")
            if importing and store.load_clip(conn, project_id, job["clip_id"])["status"] == "processing":
                store.update_clip(conn, project_id, job["clip_id"], status="failed", reason=message)

        store.system_change(project_id, fail, bump=importing)
        if importing:
            discard_clip(project_id, job["clip_id"])
        else:
            delete(*(config.export_path(project_id, job_id, fmt) for fmt in ("edl", "mp4")))

    kept = {p.name for folder in ("media", "originals", "exports") for p in (root / folder).glob("*")}
    for project_id in kept:
        with store.connect() as conn:
            try:
                clips = store.load_project(conn, project_id)["clips"]
            except ApiError:
                continue
        for clip in clips:
            if clip["status"] == "withdrawn":
                purge_clip(project_id, clip["id"])
