"""Build the sample packs, practice clips and disposable test inputs under the runtime folder.

    python scripts/prepare_demo.py --set all|fest|theatre [--source-dir PATH]

--source-dir imports approved local footage described by PATH/manifest.json:
    {"version": 1, "clips": [{"file": "take1.mp4", "id": "C01", "start_ms": 0, "local_clearance": true,
                              "ratings": {"clarity": 3, "stability": 3, "framing": 2}}]}
"""
import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "scripts")]

import scenes  # noqa: E402
from api import config, media  # noqa: E402
from api.errors import ApiError  # noqa: E402

PACKS = {"fest": [f"C{i:02d}" for i in range(1, 13)], "theatre": [f"T{i:02d}" for i in range(1, 13)]}
MAX_WORKERS = 8
# Convert and tag as BT.709: untagged RGB would be encoded as 601 and then read back as 709.
ENCODE = ["-vf", "scale=out_color_matrix=bt709:out_range=tv", "-colorspace", "bt709", "-color_primaries", "bt709",
          "-color_trc", "bt709", "-color_range", "tv", "-c:v", "libx264", "-preset", "veryfast", "-pix_fmt", "yuv420p", "-threads", "2", "-movflags", "+faststart"]


class Refused(Exception):
    pass


def require(ok, message):
    if not ok:
        raise Refused(message)


def write_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + ".tmp")
    temp.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(temp, path)


def read_json(path, default):
    return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else default


def read_private(source_dir, wanted):
    """Validate the private footage manifest. Nothing is inferred: every label and permission must be written."""
    root = Path(source_dir).resolve()
    require((root / "manifest.json").is_file(), "The source folder has no manifest.json.")
    try:
        data = json.loads((root / "manifest.json").read_text(encoding="utf-8-sig"))
    except (ValueError, OSError):
        raise Refused("manifest.json is not readable UTF-8 JSON.") from None
    require(isinstance(data, dict) and set(data) == {"version", "clips"} and data["version"] == 1
            and isinstance(data["clips"], list), "manifest.json must be {\"version\": 1, \"clips\": [...]}.")
    known = [i for ids in PACKS.values() for i in ids]
    out = {}
    for n, entry in enumerate(data["clips"], 1):
        where = f"Entry {n}"
        keys = {"file", "id", "start_ms", "local_clearance", "ratings"}
        require(isinstance(entry, dict) and set(entry) == keys, f"{where} needs exactly: {', '.join(sorted(keys))}.")
        cid, name, start = entry["id"], entry["file"], entry["start_ms"]
        require(cid in known, f"{where} has an unknown sample ID.")
        require(cid not in out, f"{cid} is listed twice.")
        require(entry["local_clearance"] is True, f"{cid} has no local clearance.")
        require(type(start) is int and start >= 0, f"{cid}: start_ms must be a whole number, 0 or more.")
        ratings = entry["ratings"]
        require(isinstance(ratings, dict) and set(ratings) == {"clarity", "stability", "framing"}
                and all(type(v) is int and 1 <= v <= 5 for v in ratings.values()),
                f"{cid}: ratings must be clarity, stability and framing, each 1 to 5.")
        require(isinstance(name, str) and name == Path(name).name and ":" not in name
                and Path(name).suffix.lower() in (".mp4", ".mov", ".webm"),
                f"{cid}: file must be a plain .mp4, .mov or .webm name inside the source folder.")
        path = (root / name).resolve()
        require(path.parent == root and path.is_file(), f"{cid}: the file is missing from the source folder.")
        out[cid] = {"path": path, "start_ms": start, "ratings": ratings}
    missing = [i for i in wanted if i not in out]
    require(not missing, "The manifest is missing: " + ", ".join(missing))
    return {i: out[i] for i in wanted}


def draw_source(clip_id, dest):
    """Render one illustrated shot as raw frames piped into ffmpeg."""
    proc = subprocess.Popen(
        ["ffmpeg", "-nostdin", "-y", "-v", "error", "-f", "rawvideo", "-pix_fmt", "rgb24",
         "-s", f"{scenes.W}x{scenes.H}", "-r", str(scenes.FPS), "-i", "pipe:0", *ENCODE, "-crf", "14", str(dest)],
        stdin=subprocess.PIPE, stderr=subprocess.DEVNULL)
    with proc:
        for i in range(scenes.FRAMES):
            proc.stdin.write(scenes.render_frame(clip_id, i).tobytes())
    if proc.returncode:
        raise ApiError("internal", "The illustration could not be encoded.")


def build_clip(clip_id, clip_dir, footage=None):
    """Runs in a worker process: one finished, verified sample clip."""
    if footage:
        return media.normalise(footage["path"], footage["start_ms"], clip_dir)
    with tempfile.TemporaryDirectory() as temp:
        source = Path(temp) / f"{clip_id}.mp4"
        draw_source(clip_id, source)
        return media.normalise(source, 0, clip_dir)


def intact(clip_dir, entry):
    folder = clip_dir / str(entry.get("media_version"))
    if not all((folder / name).is_file() and (folder / name).stat().st_size for name in media.ASSETS):
        return False
    with (folder / "proxy.mp4").open("rb") as f:
        if hashlib.file_digest(f, "sha256").hexdigest()[:16] != entry["media_version"]:
            return False
    try:
        media.verify_proxy(folder / "proxy.mp4")
    except ApiError:
        return False
    return True


def signature(clip_id, footage):
    if footage:
        with footage["path"].open("rb") as f:
            digest = hashlib.file_digest(f, "sha256").hexdigest()
        return f"{digest}:{footage['start_ms']}:{json.dumps(footage['ratings'], sort_keys=True)}"
    return hashlib.sha256(b"".join((ROOT / f).read_bytes() for f in ("scripts/scenes.py", "scripts/prepare_demo.py", "api/media.py"))).hexdigest()


def build_packs(keys, source_dir=None, workers=MAX_WORKERS):
    samples = config.runtime() / "samples"
    manifest = read_json(samples / "manifest.json", {"version": 1, "packs": {}})
    wanted = [i for k in keys for i in PACKS[k]]
    footage = read_private(source_dir, wanted) if source_dir else {}
    kind = "recording" if source_dir else "illustration"
    jobs, results, signatures = {}, {}, {}
    for key in keys:
        pack = manifest["packs"].get(key, {})
        if pack.get("media_kind") == "recording" and not source_dir:
            print(f"{key}: real recordings are present, leaving them alone.")
            continue
        signatures[key] = read_json(samples / key / "sources.json", {})
        for cid in PACKS[key]:
            sig = signature(cid, footage.get(cid))
            old = pack.get("clips", {}).get(cid) if pack.get("media_kind") == kind else None
            same = signatures[key].get(cid) == sig
            require(not (kind == "recording" and old and not same),
                    f"{cid} already holds a different real recording; it will not be replaced.")
            if old and same and intact(samples / key / cid, old):
                results[cid] = old
                print(f"{cid} up to date")
            else:
                jobs[cid] = (key, sig)

    failed = []
    started = time.monotonic()

    def finish(cid, get):
        try:
            entry = get()
        except Exception as error:  # one bad clip must not hide the others
            message = error.message if isinstance(error, ApiError) else type(error).__name__
            failed.append(cid)
            print(f"{cid} FAILED: {message}", flush=True)
            return
        if source_dir:
            entry = {**entry, "ratings": footage[cid]["ratings"]}
        results[cid] = entry
        signatures[jobs[cid][0]][cid] = jobs[cid][1]
        print(f"{cid} ready ({len(results)}/{len(wanted)}, {time.monotonic() - started:.0f}s)", flush=True)

    args = {cid: (cid, samples / key / cid, footage.get(cid)) for cid, (key, _) in jobs.items()}
    if workers and jobs:
        with ProcessPoolExecutor(min(workers, os.cpu_count() or 1, len(jobs))) as pool:
            futures = {pool.submit(build_clip, *a): cid for cid, a in args.items()}
            for future in as_completed(futures):
                finish(futures[future], future.result)
    else:
        for cid, a in args.items():
            finish(cid, lambda: build_clip(*a))

    require(not failed, "Not built: " + ", ".join(sorted(failed)))
    for key in signatures:
        manifest["packs"][key] = {"media_kind": kind, "clips": {i: results[i] for i in PACKS[key]}}
        write_json(samples / key / "sources.json", signatures[key])
    versions = [c["media_version"] for p in manifest["packs"].values() for c in p["clips"].values()]
    require(len(versions) == len(set(versions)), "Two sample clips are identical.")
    write_json(samples / "manifest.json", manifest)
    return manifest


def lavfi(dest, graph, seconds):
    """Write a disposable clip once; an existing file is never replaced."""
    if dest.is_file():
        return
    dest.parent.mkdir(parents=True, exist_ok=True)
    temp = dest.with_name(".tmp-" + dest.name)
    media.run(["ffmpeg", "-nostdin", "-y", "-v", "error", "-f", "lavfi", "-i", graph, "-t", str(seconds),
               "-an", *ENCODE, str(temp)])
    os.replace(temp, dest)


def build_extras():
    runtime = config.runtime()
    size = "size=1280x720:rate=30"
    # Unrelated practice material: abstract patterns, nothing from either event.
    practice = [f"mandelbrot={size}", f"life={size}:mold=10:ratio=0.12:death_color=0x3b2f63:life_color=0xf2c14e:seed=7",
                f"gradients={size}:speed=0.08:seed=11:nb_colors=4"]
    for n, graph in enumerate(practice, 1):
        dest = runtime / "practice" / f"{n:02d}.mp4"
        if not dest.is_file():  # same format as every other playable clip
            with tempfile.TemporaryDirectory() as temp:
                lavfi(Path(temp) / "source.mp4", graph, 4)
                made = media.normalise(Path(temp) / "source.mp4", 0, Path(temp) / "out")
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(Path(temp) / "out" / made["media_version"] / "proxy.mp4", dest)
        media.verify_proxy(dest)
        print(f"practice {n:02d}.mp4 ready")
    inputs = runtime / "test-inputs"
    for n in range(1, 6):
        dest = inputs / f"valid-{n:02d}.mp4"
        lavfi(dest, f"testsrc2={size},hue=h={(n - 1) * 70}", 6)
        media.run(["ffmpeg", "-nostdin", "-v", "error", "-xerror", "-i", str(dest), "-f", "null", "-"])
        print(f"test input {dest.name} ready")
    lavfi(inputs / "short.mp4", f"smptebars={size}", 2)
    corrupt = inputs / "corrupt.mp4"
    if not corrupt.is_file():
        corrupt.write_bytes(b"\x00\x00\x00\x18ftypisom" + b"this is not a video " * 200)
    print("test inputs short.mp4 and corrupt.mp4 ready")


def main(argv=None):
    parser = argparse.ArgumentParser(description="Build Missing Cut sample media.")
    parser.add_argument("--set", choices=("all", "fest", "theatre"), default="all", dest="which")
    parser.add_argument("--source-dir", help="folder of approved local footage with manifest.json")
    args = parser.parse_args(argv)
    keys = list(PACKS) if args.which == "all" else [args.which]
    started = time.monotonic()
    try:
        build_packs(keys, args.source_dir)
        build_extras()
    except (Refused, ApiError) as error:
        print(f"STOP: {error}", file=sys.stderr)
        return 1
    print(f"Done in {time.monotonic() - started:.0f}s.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
