"""Shared by the scripts: makes `api` importable from any folder and names the sample pack files."""
import json
import re
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

ASSETS = ("proxy.mp4", "thumb.jpg", "500.jpg", "2000.jpg", "3500.jpg")
PACKS = {"fest": "C", "theatre": "T"}
PREPARE = "Run: .venv/Scripts/python.exe scripts/prepare_demo.py --set all"


def pack_files(runtime: Path) -> tuple[dict, list[Path]]:
    """(manifest, files it names, relative to runtime). Raises ValueError if missing or malformed.

    The names are checked before they become paths, so a tampered manifest cannot reach other files.
    """
    index = Path("samples") / "manifest.json"
    try:
        manifest = json.loads((runtime / index).read_text(encoding="utf-8"))
        files = [index]
        if manifest["packs"].keys() != PACKS.keys():
            raise ValueError(f"expected packs {sorted(PACKS)}")
        for key, pack in manifest["packs"].items():
            if pack["clips"].keys() != {f"{PACKS[key]}{n:02d}" for n in range(1, 13)}:
                raise ValueError(f"pack {key} does not list its 12 clips")
            for clip_id, clip in pack["clips"].items():
                if not re.fullmatch(r"[0-9a-f]{16}", clip["media_version"]):
                    raise ValueError(f"bad media version for {clip_id}")
                files += [Path("samples", key, clip_id, clip["media_version"], name) for name in ASSETS]
    except (OSError, KeyError, TypeError, AttributeError, json.JSONDecodeError) as error:
        raise ValueError(f"sample manifest unreadable ({type(error).__name__}). {PREPARE}") from None
    missing = [f for f in files if not (runtime / f).is_file()]
    if missing:
        raise ValueError(f"{len(missing)} sample files missing, first {missing[0].as_posix()}. {PREPARE}")
    return manifest, files
