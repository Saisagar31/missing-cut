"""Paths and switches. Read from the environment on every call so tests can isolate storage."""
import os
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]


def runtime() -> Path:
    return Path(os.environ.get("MC_RUNTIME") or REPO / ".runtime").resolve()


def offline() -> bool:
    return os.environ.get("MC_OFFLINE", "").strip() not in ("", "0")  # "true" or a typo must fail safe


def db_path() -> Path:
    return runtime() / "app.sqlite3"


def clip_dir(project_id: str, clip_id: str, media_version: str) -> Path:
    """Holds proxy.mp4, thumb.jpg, 500.jpg, 2000.jpg and 3500.jpg."""
    return runtime() / "media" / project_id / clip_id / media_version


def original_dir(project_id: str, clip_id: str) -> Path:
    return runtime() / "originals" / project_id / clip_id


def export_path(project_id: str, job_id: str, fmt: str) -> Path:
    return runtime() / "exports" / project_id / f"{job_id}.{'json' if fmt == 'edl' else 'mp4'}"
