"""FFmpeg work on untrusted files. Knows paths, not projects."""
import hashlib
import json
import shutil
import subprocess
import tempfile
import time
from fractions import Fraction
from pathlib import Path
from threading import Event

from .errors import ApiError

MAX_BYTES = 250 * 1024 * 1024
MAX_SECONDS = 120
MAX_SIDE = 4096
MAX_PIXELS = 4096 * 2304
MAX_PACKETS = 30_000  # 120 s at 240 fps is 28,800
TIMEOUT = 120
FRAMES = 120
STILLS = {"500.jpg": 15, "2000.jpg": 60, "3500.jpg": 105}  # proxy frame = ms * 30 / 1000
ASSETS = ("proxy.mp4", "thumb.jpg", *STILLS)


HDR = ("smpte2084", "arib-std-b67")
# Source tags the converters understand (they also go into a filter string, so nothing else passes).
MATRICES = ("bt709", "fcc", "bt470bg", "smpte170m", "smpte240m", "bt2020nc", "gbr")
PRIMARIES = ("bt709", "bt470m", "bt470bg", "smpte170m", "smpte240m", "bt2020", "smpte431", "smpte432")
TRANSFERS = ("bt709", "bt470m", "bt470bg", "smpte170m", "smpte240m", "iec61966-2-1", "bt2020-10", "bt2020-12", *HDR)


class Cancelled(Exception):
    pass


def run(args: list[str], cancel: Event | None = None, timeout=TIMEOUT) -> str:
    """Run ffmpeg/ffprobe (args[0] is the program) and return stdout.

    stderr is discarded on purpose: it quotes local paths.
    """
    if cancel is not None and cancel.is_set():
        raise Cancelled()
    try:
        process = subprocess.Popen(
            args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except OSError:
        raise ApiError("internal", "The media tool could not be started.") from None
    deadline = time.monotonic() + timeout
    with process:
        try:
            while True:
                try:
                    out, _ = process.communicate(timeout=0.1)
                    break
                except subprocess.TimeoutExpired:
                    if cancel is not None and cancel.is_set():
                        raise Cancelled() from None
                    if time.monotonic() > deadline:
                        raise ApiError("unsupported_media", "Media processing timed out.") from None
        finally:
            if process.poll() is None:
                process.kill()
                process.wait()
    if process.returncode:
        raise ApiError("unsupported_media", "The media could not be processed.")
    return out.decode("utf-8", "replace")


def _input(path) -> list[str]:
    """Input options that stop a disguised playlist from opening other files or URLs."""
    try:
        with open(path, "rb") as f:
            head = f.read(12)
    except OSError:
        raise ApiError("unsupported_media", "The media file could not be read.") from None
    if head[4:8] in (b"ftyp", b"moov", b"mdat", b"wide", b"free", b"skip", b"pnot"):
        demuxer = ["-f", "mov", "-enable_drefs", "0"]
    elif head[:4] == b"\x1a\x45\xdf\xa3":
        demuxer = ["-f", "matroska"]
    else:
        raise ApiError("unsupported_media", "Only MP4, MOV and WebM video is supported.")
    # Absolute, so a leading dash or "name:" is never read as an option or protocol.
    return ["-protocol_whitelist", "file", *demuxer, "-i", str(Path(path).resolve())]


def _ffprobe(path, cancel, *options) -> dict:
    return json.loads(run(["ffprobe", "-v", "error", "-max_pixels", str(MAX_PIXELS), *options, "-of", "json", *_input(path)], cancel))


def _number(value, kind=float):
    try:
        return kind(value)
    except (TypeError, ValueError, ZeroDivisionError):
        return None


def probe(path, cancel: Event | None = None) -> dict:
    data = _ffprobe(path, cancel, "-show_streams", "-show_format")
    streams = data.get("streams", [])
    video = next((s for s in streams if s.get("codec_type") == "video"
                  and not s.get("disposition", {}).get("attached_pic")), None)
    if not video or not video.get("width") or not video.get("height") or not video.get("codec_name"):
        raise ApiError("unsupported_media", "No decodable video was found.")
    duration = _number(video.get("duration")) or _number(data.get("format", {}).get("duration"))
    if duration is None:  # browser-recorded WebM has no duration header: read packet times, no decoding
        packets = _ffprobe(path, cancel, "-select_streams", str(video["index"]),
                           "-read_intervals", f"%+#{MAX_PACKETS}", "-show_entries", "packet=pts_time").get("packets", [])
        if len(packets) >= MAX_PACKETS:
            raise ApiError("unsupported_media", "The video has too many frames.")
        times = [t for p in packets if (t := _number(p.get("pts_time"))) is not None]
        duration = max(times) - min(times) if times else 0.0
    rotation = next((d["rotation"] for d in video.get("side_data_list", []) if "rotation" in d), 0)
    return {
        "codec": video["codec_name"], "width": video["width"], "height": video["height"],
        "fps": float(_number(video.get("avg_frame_rate"), Fraction) or 0),
        "frames": _number(video.get("nb_frames"), int), "duration": duration,
        "has_audio": any(s.get("codec_type") == "audio" for s in streams),
        "pix_fmt": video.get("pix_fmt"), "rotation": int(rotation) % 360, "index": video["index"],
        **{k: video.get(k) for k in ("color_space", "color_primaries", "color_transfer", "color_range")},
    }


def _colour(info) -> tuple[str, bool]:
    """setparams filter naming what the source pixels are, and whether they are HDR."""
    def known(key, allowed, default):
        return info[key] if info[key] in allowed else default

    hdr = info["color_transfer"] in HDR
    hd = info["width"] >= 1280 or info["height"] >= 720
    guess = "bt709" if hd else "smpte170m"  # untagged: HD is 709, SD is 601
    pix = info["pix_fmt"] or ""
    rgb = pix.startswith(("rgb", "bgr", "gbr", "argb", "abgr", "0rgb", "0bgr", "pal8"))
    matrix = "gbr" if rgb else known("color_space", MATRICES, "bt2020nc" if hdr else guess)
    primaries = known("color_primaries", PRIMARIES, "bt2020" if hdr else guess)
    transfer = known("color_transfer", TRANSFERS, guess)
    full = info["color_range"] == "pc" or (info["color_range"] != "tv" and (rgb or pix.startswith("yuvj")))
    return (f"setparams=colorspace={matrix}:color_primaries={primaries}:color_trc={transfer}"
            f":range={'pc' if full else 'tv'}"), hdr


def verify_proxy(path, cancel: Event | None = None) -> None:
    """Raise unless the file is exactly the proxy format and decodes completely."""
    streams = _ffprobe(path, cancel, "-count_frames", "-show_streams").get("streams", [])
    want = {"codec_type": "video", "codec_name": "h264", "width": 1280, "height": 720, "pix_fmt": "yuv420p",
            "color_space": "bt709", "color_transfer": "bt709", "color_primaries": "bt709", "color_range": "tv",
            "sample_aspect_ratio": "1:1", "r_frame_rate": "30/1", "avg_frame_rate": "30/1",
            "nb_read_frames": str(FRAMES)}
    if len(streams) != 1 or any(streams[0].get(k) != v for k, v in want.items()):
        raise ApiError("unsupported_media", "The proxy does not match the required format.")
    run(["ffmpeg", "-nostdin", "-v", "error", "-xerror", *_input(path), "-f", "null", "-"], cancel)


def normalise(source, start_ms: int, dest_dir, cancel: Event | None = None) -> dict:
    """Write ASSETS to dest_dir/<media_version>/ in one rename, or leave nothing."""
    if type(start_ms) is not int or start_ms < 0:
        raise ApiError("invalid_input", "The start must be a whole number of milliseconds, 0 or more.")
    source_input = _input(source)
    if Path(source).stat().st_size > MAX_BYTES:
        raise ApiError("too_large", "The file is larger than 250 MiB.")
    info = probe(source, cancel)
    if max(info["width"], info["height"]) > MAX_SIDE or info["width"] * info["height"] > MAX_PIXELS:
        raise ApiError("unsupported_media", "The video resolution is too large.")
    if info["duration"] > MAX_SECONDS:
        raise ApiError("invalid_input", f"The source is longer than {MAX_SECONDS} seconds.")
    short = ApiError("invalid_input", "The source does not have 4 seconds of video after that start.")
    if start_ms >= info["duration"] * 1000:
        raise short

    first = (start_ms * 30 + 500) // 1000
    # Frames are cut by index after fps=30, so the seek is decode-accurate by construction.
    # The single scale folds in the sample aspect ratio (dar) without a huge intermediate frame.
    tags, hdr = _colour(info)
    if hdr:  # linear light at 203 nit reference white (BT.2408), then roll off only the highlights
        resize = ""
        convert = ("zscale=t=linear:npl=203,format=gbrpf32le,zscale=p=bt709,tonemap=mobius:param=0.8:desat=0,"
                   "zscale=t=bt709:m=bt709:r=tv,")
    else:
        resize = ":out_color_matrix=bt709:out_primaries=bt709:out_transfer=bt709:out_range=tv"
        convert = ""
    filters = (
        f"{tags},setpts=PTS-STARTPTS,fps=30,trim=start_frame={first}:end_frame={first + FRAMES},setpts=PTS-STARTPTS,"
        "scale=w='if(gt(dar,16/9),1280,max(2,trunc(360*dar)*2))':h='if(gt(dar,16/9),max(2,trunc(640/dar)*2),720)'"
        f"{resize},{convert}format=yuv420p,pad=1280:720:(ow-iw)/2:(oh-ih)/2,setsar=1,sidedata=mode=delete"
    )
    dest_dir = Path(dest_dir).resolve()
    created = not dest_dir.exists()
    dest_dir.mkdir(parents=True, exist_ok=True)
    temp = Path(tempfile.mkdtemp(prefix=".tmp-", dir=dest_dir))
    try:
        proxy = temp / "proxy.mp4"
        run(["ffmpeg", "-nostdin", "-n", "-v", "error", "-xerror", "-err_detect", "explode",
             "-max_pixels", str(MAX_PIXELS), *source_input,
             "-map", f"0:{info['index']}", "-an", "-sn", "-dn", "-map_metadata", "-1", "-map_chapters", "-1",
             "-vf", filters, "-frames:v", str(FRAMES),
             "-c:v", "libx264", "-preset", "veryfast", "-crf", "21", "-a53cc", "0",
             "-fflags", "+bitexact", "-flags:v", "+bitexact", "-movflags", "+faststart", str(proxy)], cancel)
        counted = _ffprobe(proxy, cancel, "-count_frames", "-show_entries", "stream=nb_read_frames")
        if [s.get("nb_read_frames") for s in counted.get("streams", [])] != [str(FRAMES)]:
            raise short
        verify_proxy(proxy, cancel)
        for name, frame, size in [*((n, f, "") for n, f in STILLS.items()), ("thumb.jpg", 60, "320:180:")]:
            run(["ffmpeg", "-nostdin", "-n", "-v", "error", *_input(proxy), "-vf",
                 # JPEG is read as full-range BT.601, so convert from the proxy's BT.709.
                 f"select=eq(n\\,{frame}),scale={size}in_color_matrix=bt709:out_color_matrix=bt601:out_range=pc,format=yuvj420p",
                 "-frames:v", "1", "-q:v", "3", "-update", "1", str(temp / name)], cancel)
            if not (temp / name).is_file():
                raise ApiError("internal", "A still image could not be written.")
        with proxy.open("rb") as f:
            version = hashlib.file_digest(f, "sha256").hexdigest()[:16]
        _promote(temp, dest_dir / version)
    finally:
        shutil.rmtree(temp, ignore_errors=True)
        if created and not any(dest_dir.iterdir()):
            dest_dir.rmdir()
    return {"media_version": version, "first_frame": first, "frame_count": FRAMES}


def _promote(temp: Path, final: Path) -> None:
    for attempt in range(10):
        if all((final / name).is_file() for name in ASSETS):
            return  # same bytes already promoted
        try:
            temp.rename(final)
            return
        except OSError:
            time.sleep(0.05 * attempt)  # Windows scanners briefly lock fresh files
    raise ApiError("internal", "The processed media could not be saved.")
