"""Stand-alone check of a downloaded reel. Needs only ffmpeg/ffprobe on PATH.

Usage: python scripts/verify_export.py PATH
Deliberately shares no code with the app, so it can catch the app's own mistakes.
It cannot tell whether the shots are in the right order: compare with the EDL for that.
"""
import json
from pathlib import Path
import subprocess
import sys

INPUT = ["-protocol_whitelist", "file", "-f", "mov"]


def tool(*args):
    return subprocess.run(args, capture_output=True, text=True, timeout=120)


def main(argv):
    if len(argv) != 2 or not Path(argv[1]).is_file():
        print("usage: verify_export.py PATH  (PATH must be an existing MP4 file)")
        return 2
    path = str(Path(argv[1]).resolve())
    decode = tool("ffmpeg", "-nostdin", "-v", "error", "-xerror", "-err_detect", "explode",
                  *INPUT, "-i", path, "-map", "0", "-f", "null", "-")
    probe = tool("ffprobe", "-v", "error", *INPUT, "-of", "json", "-show_entries",
                 "stream=codec_type,codec_name,width,height,avg_frame_rate,pix_fmt,duration:"
                 "frame=media_type,best_effort_timestamp_time", path)
    info = json.loads(probe.stdout or "{}") if probe.returncode == 0 else {}
    streams = info.get("streams", [])
    video = next((s for s in streams if s.get("codec_type") == "video"), {})
    times = [float(f["best_effort_timestamp_time"]) for f in info.get("frames", [])
             if f.get("media_type") == "video" and "best_effort_timestamp_time" in f]
    even = bool(times) and all(abs(t - i / 30) <= 0.001 for i, t in enumerate(times))
    seconds = f"{float(video.get('duration', 0)):.3f}"
    rows = [
        ("full decode", "ok" if decode.returncode == 0 else "errors", "ok"),
        ("video streams", sum(s.get("codec_type") == "video" for s in streams), 1),
        ("other streams", sum(s.get("codec_type") != "video" for s in streams), 0),
        ("codec", video.get("codec_name"), "h264"),
        ("pixel format", video.get("pix_fmt"), "yuv420p"),
        ("size", f"{video.get('width')}x{video.get('height')}", "1280x720"),
        ("frame rate", video.get("avg_frame_rate"), "30/1"),
        ("decoded frames", len(times), 600),
        ("seconds", seconds, "20.000"),
        ("even timestamps", "yes" if even else "no", "yes"),
    ]
    print(f"{'check':<16} {'measured':<10} {'required':<10} result")
    for name, got, want in rows:
        print(f"{name:<16} {str(got):<10} {str(want):<10} {'PASS' if got == want else 'FAIL'}")
    bad = sum(got != want for _, got, want in rows)
    print(f"{bad} defect(s)" if bad else "No defects. Shot order is not checked here.")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
