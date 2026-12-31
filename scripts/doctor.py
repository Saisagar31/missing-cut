"""Check this machine can run Missing Cut. Installs and downloads nothing.

Exit codes: 0 everything ready; 1 a check of the engine half failed;
2 the engine half is ready but web/dist is not built yet (Saisagar's half).
"""
import importlib
import shutil
import sqlite3
import subprocess
import sys

import common

# import name -> distribution in api/requirements.lock
DEPENDENCIES = {"fastapi": "fastapi", "starlette": "starlette", "pydantic": "pydantic",
                "uvicorn": "uvicorn", "python_multipart": "python-multipart", "PIL": "pillow",
                "google.genai": "google-genai", "httpx": "httpx", "pytest": "pytest"}


def tool(name: str, *args: str) -> str:
    """stdout of a tool found on PATH. Raises with a short reason."""
    exe = shutil.which(name)
    if not exe:
        raise RuntimeError("not on PATH. Install FFmpeg (full build) and open a new terminal")
    return subprocess.run([exe, *args], capture_output=True, text=True, errors="replace",
                          timeout=60, check=True).stdout


def python_version() -> str:
    version = "{}.{}.{}".format(*sys.version_info)
    if sys.version_info[:2] != (3, 12):
        raise RuntimeError(f"found {version}. Create .venv with: py -3.12 -m venv .venv")
    return version


def samples() -> str:
    from PIL import Image

    from api import config, media

    _, files = common.pack_files(config.runtime())
    for file in files[1:]:
        path = config.runtime() / file
        try:
            if path.suffix == ".mp4":
                media.verify_proxy(path)
            else:
                with Image.open(path) as image:
                    image.load()
        except Exception as error:
            raise RuntimeError(f"{file.as_posix()} does not decode: {getattr(error, 'message', type(error).__name__)} {common.PREPARE}") from None
    return "2 packs, 24 clips, every file decodes"


def main() -> int:
    failed = False

    def check(label, probe):
        nonlocal failed
        try:
            print(f"OK    {label}: {probe()}")
        except Exception as error:
            failed = True
            reason = str(error) if isinstance(error, (RuntimeError, ValueError)) else type(error).__name__
            print(f"FAIL  {label}: {reason}")

    check("Python 3.12", python_version)
    for module, distribution in DEPENDENCIES.items():
        def imported(module=module):
            try:
                importlib.import_module(module)
            except ImportError:
                raise RuntimeError("cannot import. Use .venv/Scripts/python.exe, or install api/requirements.lock") from None
            return "imported"
        check(f"dependency {distribution}", imported)
    check("SQLite", lambda: sqlite3.connect(":memory:").execute("select sqlite_version()").fetchone()[0])
    for name in ("ffmpeg", "ffprobe"):
        check(name, lambda name=name: tool(name, "-version").split()[2])

    def x264():
        if " libx264 " not in tool("ffmpeg", "-hide_banner", "-encoders"):
            raise RuntimeError("this FFmpeg build has no libx264 encoder. Install a full build")
        return "encoder present"
    check("libx264", x264)
    check("sample packs", samples)

    built = (common.REPO / "web" / "dist" / "index.html").is_file()
    print("OK    web/dist: built" if built else "TODO  web/dist: UI not built yet (Saisagar's half)")
    if failed:
        print("Engine half: NOT ready.")
        return 1
    print("Engine half: ready." if built else "Engine half: ready. The API runs without the UI.")
    return 0 if built else 2


if __name__ == "__main__":
    sys.exit(main())
