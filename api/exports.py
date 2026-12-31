"""EDL and silent MP4 export. Knows files and wire dicts, not the database."""
import json
import os
import shutil
import tempfile
from pathlib import Path
from threading import Event

from api import media
from api.errors import ApiError

FRAMES = 600
# Frames either side of the 4/8/12/16 s joins, plus the first and last frame.
EDGES = (0, 119, 120, 239, 240, 359, 360, 479, 480, 599)
# Mean absolute RGB difference allowed in any 10x10 block of a 160x90 frame.
# Per block, so two shots that differ only in one corner still count as different.
TOLERANCE = 10
_IN = ["-protocol_whitelist", "file", "-f", "mov"]  # never let a file be sniffed as a playlist


def build_edl(project: dict, revision: dict) -> dict:
    """Allow-listed copy: nothing from the project reaches the file unless named here."""
    clips = {clip["id"]: clip for clip in project["clips"]}
    ids = list(revision["clip_ids"])
    versions = {i: revision["media_versions"][i] for i in ids}
    for i in ids:
        if i not in clips or clips[i]["media_version"] != versions[i]:
            raise ApiError("stale_version", "A shot changed since this cut was saved. Draft it again.")
    action = revision["action"]
    keys = ("type", "in", "out") if action["type"] == "swap" else ("type", "clip_id", "restored_id")
    return {
        "project_id": project["id"], "revision": revision["id"], "parent": revision["parent_id"],
        "fps": project["fps"], "target_frames": project["target_frames"],
        "clip_ids": ids, "locks": list(revision["locks"]), "media_versions": versions,
        "action": {k: action[k] for k in keys if action.get(k) is not None},
        "shots": [{"id": i, "first_frame": clips[i]["first_frame"],
                   "frame_count": clips[i]["frame_count"]} for i in ids],
    }


def _defect(message: str) -> ApiError:
    return ApiError("unsupported_media", message)


def _edge_frames(path: Path, numbers, out: Path, cancel) -> list[bytes]:
    pick = "+".join(f"eq(n\\,{n})" for n in numbers)
    media.run(["ffmpeg", "-nostdin", "-y", "-v", "error", *_IN, "-i", str(path),
               "-vf", f"select={pick},scale=160:90,format=rgb24", "-fps_mode", "passthrough",
               "-f", "rawvideo", str(out)], cancel=cancel)
    data, size = out.read_bytes(), 160 * 90 * 3
    if len(data) != size * len(numbers):
        raise _defect("Could not decode the frames at the shot boundaries.")
    return [data[i:i + size] for i in range(0, len(data), size)]


def _worst_block(a: bytes, b: bytes) -> float:
    blocks = [0] * (16 * 9)
    for i, (x, y) in enumerate(zip(a, b)):
        pixel = i // 3
        blocks[pixel // 1600 * 16 + pixel % 160 // 10] += abs(x - y)
    return max(blocks) / 300


def verify_reel(path: Path, proxies: list[Path] | None = None, cancel: Event | None = None) -> dict:
    path = Path(path).resolve()
    if not path.is_file():
        raise _defect("The video file is missing.")
    media.run(["ffmpeg", "-nostdin", "-v", "error", "-xerror", "-err_detect", "explode",
               *_IN, "-i", str(path), "-map", "0", "-f", "null", "-"], cancel=cancel)
    info = json.loads(media.run(
        ["ffprobe", "-v", "error", *_IN, "-show_entries",
         "stream=codec_type,codec_name,width,height,avg_frame_rate,pix_fmt,duration:"
         "format=duration:frame=media_type,best_effort_timestamp_time",
         "-of", "json", str(path)], cancel=cancel))
    streams = info.get("streams", [])
    if [s.get("codec_type") for s in streams] != ["video"]:
        raise _defect("The video must hold exactly one video stream and no audio.")
    video = streams[0]
    want = {"codec_name": "h264", "pix_fmt": "yuv420p", "width": 1280, "height": 720,
            "avg_frame_rate": "30/1"}
    wrong = [key for key, value in want.items() if video.get(key) != value]
    if wrong:
        raise _defect("Wrong video format: " + ", ".join(wrong) + ".")
    times = [float(f["best_effort_timestamp_time"]) for f in info.get("frames", [])
             if "best_effort_timestamp_time" in f]
    if len(times) != FRAMES:
        raise _defect(f"Expected {FRAMES} frames, decoded {len(times)}.")
    if any(abs(t - i / 30) > 0.001 for i, t in enumerate(times)):
        raise _defect("Frame timestamps are not an even 30 per second from zero.")
    for duration in (video.get("duration"), info.get("format", {}).get("duration")):
        if duration is None or abs(float(duration) - FRAMES / 30) > 0.001:
            raise _defect("The video is not exactly 20 seconds long.")
    if proxies is not None:
        if len(proxies) != 5:
            raise _defect("Exactly five source shots are needed.")
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            raw = Path(tmp) / "frames.rgb"
            got = _edge_frames(path, EDGES, raw, cancel)
            for slot, proxy in enumerate(proxies):
                source = _edge_frames(Path(proxy).resolve(), (0, 119), raw, cancel)
                for output, original in zip(got[slot * 2:slot * 2 + 2], source):
                    if _worst_block(output, original) > TOLERANCE:
                        raise _defect(f"Shot {slot + 1} does not match its source.")
    return {"codec": "h264", "pix_fmt": "yuv420p", "width": 1280, "height": 720, "fps": "30/1",
            "frames": len(times), "duration": float(video["duration"]), "has_audio": False}


def _stop_if(cancel: Event | None) -> None:
    if cancel is not None and cancel.is_set():
        raise media.Cancelled()


def render(proxies: list[Path], dest: Path, cancel: Event | None = None) -> None:
    """Join five proxies in the given order, verify, then publish. Never overwrites dest."""
    dest = Path(dest).resolve()
    if len(proxies) != 5:
        raise _defect("Exactly five source shots are needed.")
    if os.path.lexists(dest):
        raise ApiError("internal", "That export already exists.")
    dest.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".render-", dir=dest.parent,
                                     ignore_cleanup_errors=True) as tmp:
        work = Path(tmp)
        # Private copies under our own names: the list file never holds outside text,
        # and what gets verified is exactly what gets joined.
        copies = [work / f"{slot}.mp4" for slot in range(5)]
        for source, copy in zip(proxies, copies):
            _stop_if(cancel)
            try:
                shutil.copyfile(source, copy)
            except OSError:
                raise _defect("A source shot is missing.") from None
            media.verify_proxy(copy, cancel)
        cut = work / "cut.txt"
        cut.write_text("".join(f"file '{c.name}'\n" for c in copies), encoding="utf-8", newline="\n")
        out = work / "out.mp4"
        media.run(["ffmpeg", "-nostdin", "-n", "-v", "error", "-f", "concat", "-safe", "1",
                   "-i", str(cut), "-c", "copy", "-movflags", "+faststart", str(out)], cancel=cancel)
        verify_reel(out, copies, cancel)
        _stop_if(cancel)
        try:
            # A hard link publishes atomically and, unlike rename on POSIX, refuses to replace.
            # shortcut: needs NTFS or a POSIX filesystem, add a fallback if runtime moves to FAT.
            os.link(out, dest)
        except FileExistsError:
            raise ApiError("internal", "That export already exists.") from None
