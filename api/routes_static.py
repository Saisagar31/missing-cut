"""The demo walkthrough files and the built UI. Included after every API router."""
from fastapi import APIRouter
from fastapi.responses import FileResponse, JSONResponse
from fastapi.routing import APIRoute
from starlette.routing import Match

from api import config
from api.errors import ApiError


class _OutsideApi(APIRoute):
    """Never claims /api, so unknown API paths stay the app's JSON 404 and wrong methods stay 405."""

    def matches(self, scope):
        if scope["path"] == "/api" or scope["path"].startswith("/api/"):
            return Match.NONE, {}
        return super().matches(scope)


router = APIRouter(route_class=_OutsideApi)
DIST = config.REPO / "web" / "dist"
DEMO = {"manifest.json": "application/json", "original.mp4": "video/mp4",
        "a.mp4": "video/mp4", "b.mp4": "video/mp4"}
READ = ["GET", "HEAD"]


def _missing(message: str) -> JSONResponse:
    return JSONResponse(ApiError("not_found", message).body(), status_code=404)


@router.api_route("/demo/{name:path}", methods=READ, include_in_schema=False)
def demo(name: str):
    file = config.runtime() / "demo" / name
    if name not in DEMO or not file.is_file():
        return _missing("No such walkthrough file.")
    return FileResponse(file, media_type=DEMO[name])


@router.api_route("/{path:path}", methods=READ, include_in_schema=False)
def web(path: str):
    index = DIST / "index.html"
    if not index.is_file():
        return _missing("The UI is not built yet. The API is under /api.")
    parts = [p for p in path.split("/") if p]
    # Checked before touching the disk: dot segments, drive letters, streams and UNC never resolve.
    if "//" in path or any(p.startswith(".") or set(p) & set("\\:\0") for p in parts):
        return _missing("No such file.")
    file = DIST.joinpath(*parts)
    if parts and file.is_file() and file.resolve().is_relative_to(DIST.resolve()):
        return FileResponse(file)
    if parts and "." in parts[-1]:
        return _missing("No such file.")
    return FileResponse(index)
