import json
import subprocess
import threading
import time

import pytest

from api import media
from api.errors import ApiError


def ffmpeg(*args):
    subprocess.run(["ffmpeg", "-nostdin", "-y", "-v", "error", *map(str, args)], check=True)


def make(path, size="320x180", rate=30, seconds=4.2, extra=()):
    ffmpeg("-f", "lavfi", "-i", f"testsrc2=size={size}:rate={rate}:duration={seconds}", *extra,
           "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", path)
    return path


def luma(path, frame, crop="iw:ih:0:0"):
    """Mean stored Y of one frame region."""
    out = subprocess.run(
        ["ffmpeg", "-nostdin", "-v", "error", "-i", str(path), "-vf",
         f"select=eq(n\\,{frame}),extractplanes=y,crop={crop}", "-frames:v", "1", "-f", "rawvideo", "-"],
        check=True, capture_output=True).stdout
    return sum(out) / len(out)


def proxy_of(source, tmp_path, start=0):
    result = media.normalise(source, start, tmp_path / "out")
    folder = tmp_path / "out" / result["media_version"]
    assert sorted(p.name for p in folder.iterdir()) == sorted(media.ASSETS)
    assert [p.name for p in (tmp_path / "out").iterdir()] == [folder.name]
    media.verify_proxy(folder / "proxy.mp4")
    return result, folder / "proxy.mp4"


def rejected(source, tmp_path, start=0, code=None):
    with pytest.raises(ApiError) as caught:
        media.normalise(source, start, tmp_path / "out")
    assert not (tmp_path / "out").exists()
    message = caught.value.message
    assert str(tmp_path) not in message and tmp_path.name not in message
    if code:
        assert caught.value.code == code
    return caught.value


def test_landscape_and_reuse(tmp_path):
    source = make(tmp_path / "a.mp4")
    first, proxy = proxy_of(source, tmp_path)
    assert first == {"media_version": first["media_version"], "first_frame": 0, "frame_count": 120}
    stamp = proxy.stat().st_mtime_ns
    assert proxy_of(source, tmp_path)[0] == first
    assert proxy.stat().st_mtime_ns == stamp
    assert proxy.read_bytes().index(b"moov") < proxy.read_bytes().index(b"mdat")


@pytest.mark.parametrize("size,extra", [("180x320", ()), ("320x180", ("-vf", "setsar=1/3"))])
def test_narrow_sources_are_pillarboxed(tmp_path, size, extra):
    _, proxy = proxy_of(make(tmp_path / "p.mp4", size=size, extra=extra), tmp_path)
    assert luma(proxy, 10, "200:720:0:0") < 20 and luma(proxy, 10, "200:720:1080:0") < 20
    assert luma(proxy, 10, "200:720:540:0") > 60


def test_rotation_is_respected(tmp_path):
    flat = make(tmp_path / "flat.mp4")
    turned = tmp_path / "turned.mp4"
    ffmpeg("-display_rotation", "90", "-i", flat, "-c", "copy", turned)
    assert media.probe(turned)["rotation"] in (90, 270)
    _, proxy = proxy_of(turned, tmp_path)
    assert luma(proxy, 10, "200:720:0:0") < 20 and luma(proxy, 10, "200:720:540:0") > 60


@pytest.mark.parametrize("rate,extra", [
    (25, ()), (60, ()),
    (30, ("-vf", "select='not(mod(n,3))+lt(n,40)'", "-fps_mode", "vfr")),
])
def test_frame_rates(tmp_path, rate, extra):
    proxy_of(make(tmp_path / "r.mp4", rate=rate, extra=extra), tmp_path)


def test_audio_and_metadata_are_stripped(tmp_path):
    source = tmp_path / "phone.mov"
    ffmpeg("-f", "lavfi", "-i", "testsrc2=size=320x180:rate=30:duration=5",
           "-f", "lavfi", "-i", "sine=duration=5", "-c:v", "libx264", "-c:a", "aac",
           "-metadata", "location=+17.3850+078.4867/", "-metadata", "title=SecretPhoneName",
           "-metadata:s:v", "handler_name=SecretCamera", source)
    assert media.probe(source)["has_audio"] and b"SecretPhoneName" in source.read_bytes()
    _, proxy = proxy_of(source, tmp_path)
    data = proxy.read_bytes()
    assert not any(s in data for s in (b"SecretPhoneName", b"SecretCamera", b"17.3850"))
    assert not media.probe(proxy)["has_audio"]


@pytest.mark.parametrize("name", ["-i lead.mp4", "it's 100% %03d ünïcode 映画.mp4"])
def test_unusual_names(tmp_path, name):
    folder = tmp_path / "o'dd %d dir"
    folder.mkdir()
    source = make(folder / "plain.mp4").rename(folder / name)
    result = media.normalise(source, 0, folder / "out %03d")
    assert (folder / "out %03d" / result["media_version"] / "500.jpg").is_file()


def counter(path, seconds=6):
    """Every frame is flat grey with luma 16 + frame number."""
    ffmpeg("-f", "lavfi", "-i", f"color=black:size=320x180:rate=30:duration={seconds},format=yuv420p,"
           "geq=lum='16+N':cb=128:cr=128", "-c:v", "libx264", "-qp", "0", "-g", "250", path)
    return path


@pytest.mark.parametrize("start_ms,first", [(0, 0), (1000, 30), (1234, 37)])
def test_start_offset_is_frame_accurate(tmp_path, start_ms, first):
    source = counter(tmp_path / "c.mp4")
    result, proxy = proxy_of(source, tmp_path, start_ms)
    assert result["first_frame"] == first
    for frame in (0, 60, 119):
        assert abs(luma(proxy, frame) - (16 + first + frame)) < 0.6


@pytest.mark.parametrize("start", [-1, 1.5, True, "0", 2100, 6000, 10**12])
def test_bad_start(tmp_path, start):
    rejected(counter(tmp_path / "c.mp4"), tmp_path, start, "invalid_input")


def test_short_corrupt_and_text(tmp_path):
    rejected(make(tmp_path / "short.mp4", seconds=3), tmp_path, code="invalid_input")
    whole = make(tmp_path / "whole.mp4", extra=("-movflags", "+faststart")).read_bytes()
    (tmp_path / "cut.mp4").write_bytes(whole[: len(whole) // 2])
    rejected(tmp_path / "cut.mp4", tmp_path)
    (tmp_path / "text.mp4").write_text("hello, not a video")
    rejected(tmp_path / "text.mp4", tmp_path, code="unsupported_media")
    rejected(tmp_path / "missing.mp4", tmp_path, code="unsupported_media")


def test_limits(tmp_path, monkeypatch):
    source = make(tmp_path / "a.mp4")
    monkeypatch.setattr(media, "MAX_SIDE", 200)
    rejected(source, tmp_path, code="unsupported_media")
    monkeypatch.setattr(media, "MAX_SECONDS", 1)
    monkeypatch.setattr(media, "MAX_SIDE", 4096)
    rejected(source, tmp_path, code="invalid_input")
    monkeypatch.setattr(media, "MAX_BYTES", 10)
    rejected(source, tmp_path, code="too_large")


def test_webm_without_duration(tmp_path):
    live = tmp_path / "live.webm"
    ffmpeg("-f", "lavfi", "-i", "testsrc2=size=320x180:rate=30:duration=5", "-c:v", "libvpx",
           "-f", "webm", "-live", "1", live)
    proxy_of(live, tmp_path)


def test_packet_flood_and_oversized_frames_stop_at_probe(tmp_path, monkeypatch):
    live = tmp_path / "live.webm"
    ffmpeg("-f", "lavfi", "-i", "testsrc2=s=64x64:r=30:d=3", "-c:v", "libvpx", "-f", "webm", "-live", "1", live)
    assert media.probe(live)["duration"] > 2.5
    monkeypatch.setattr(media, "MAX_PACKETS", 50)
    with pytest.raises(ApiError, match="too many frames"):
        media.probe(live)
    big = tmp_path / "big.mov"  # small file, 17.6 million pixels a frame
    ffmpeg("-f", "lavfi", "-i", "color=black:s=4200x4200:r=1:d=1", "-c:v", "png", big)
    with pytest.raises(ApiError) as caught:
        media.probe(big)
    assert caught.value.code == "unsupported_media"


def test_playlist_attack(tmp_path):
    victim = make(tmp_path / "victim.mp4")
    payloads = {
        "hls": f"#EXTM3U\n#EXT-X-TARGETDURATION:5\n#EXTINF:5,\n{victim.as_posix()}\n#EXT-X-ENDLIST\n",
        "concat": "ffconcat version 1.0\nfile 'victim.mp4'\n",
        "url": "#EXTM3U\n#EXTINF:5,\nhttp://127.0.0.1:9/x.ts\n#EXT-X-ENDLIST\n",
    }
    for name, body in payloads.items():
        for prefix in (b"", b"\x00\x00\x00\x08ftyp", b"\x1a\x45\xdf\xa3"):  # plain, and past the sniffer
            evil = tmp_path / f"{name}.mp4"
            evil.write_bytes(prefix + body.encode())
            rejected(evil, tmp_path, code="unsupported_media")


def test_protocol_whitelist_holds():
    done = subprocess.run(["ffprobe", "-v", "error", "-protocol_whitelist", "file", "-i", "http://127.0.0.1:9/x"],
                          capture_output=True)
    assert done.returncode and b"not on whitelist" in done.stderr


SLOW = ["ffmpeg", "-nostdin", "-v", "error", "-re", "-f", "lavfi", "-i", "testsrc2=duration=60", "-f", "null", "-"]


def test_run_cancel_and_timeout(monkeypatch):
    processes = []
    popen = subprocess.Popen
    monkeypatch.setattr(media.subprocess, "Popen", lambda *a, **k: processes.append(popen(*a, **k)) or processes[-1])
    cancel = threading.Event()
    threading.Timer(0.3, cancel.set).start()
    began = time.monotonic()
    with pytest.raises(media.Cancelled):
        media.run(SLOW, cancel)
    with pytest.raises(ApiError, match="timed out"):
        media.run(SLOW, timeout=0.3)
    assert time.monotonic() - began < 5
    assert len(processes) == 2 and all(p.poll() is not None for p in processes)


def test_cancel_mid_normalise_leaves_nothing(tmp_path, monkeypatch):
    source = make(tmp_path / "a.mp4")
    cancel = threading.Event()
    real = media.run

    def cancel_at_stills(args, event=None, timeout=media.TIMEOUT):
        if "-q:v" in args:
            cancel.set()
        return real(args, event, timeout)

    monkeypatch.setattr(media, "run", cancel_at_stills)
    with pytest.raises(media.Cancelled):
        media.normalise(source, 0, tmp_path / "out", cancel)
    assert not (tmp_path / "out").exists()


# Left half grey (128,128,128), right half red (200,40,40). The expected BT.709 limited-range
# Y, Cb, Cr values are computed by hand from those RGB numbers.
GREY, RED = (126, 128, 128), (80, 112, 198)
PATCHES = ("color=0x808080:s=320x360:r=30:d=4,format=gbrp[a];color=0xC82828:s=320x360:r=30:d=4,format=gbrp[b];"
           "[a][b]hstack,setparams=range=pc:color_primaries=bt709:color_trc=bt709:colorspace=gbr,")
UNTAGGED = ",setparams=colorspace=unknown:color_primaries=unknown:color_trc=unknown"


def hdr(transfer):
    return (f"zscale=t=linear:npl=203,format=gbrpf32le,zscale=p=bt2020:t={transfer}:m=2020_ncl:r=tv:npl=203,"
            "format=yuv420p10le")


H265 = ("-c:v", "libx265", "-preset", "ultrafast", "-x265-params", "log-level=none", "-tag:v", "hvc1")
H264 = ("-c:v", "libx264", "-preset", "ultrafast")
SOURCES = {
    "hlg": (hdr("arib-std-b67"), H265),
    "pq": (hdr("smpte2084"), H265),
    "sd601": ("zscale=p=170m:t=601:m=170m:r=tv,format=yuv420p", H264),
    "sd_untagged": ("zscale=p=170m:t=601:m=170m:r=tv,format=yuv420p" + UNTAGGED, H264),
    "hd_untagged": ("scale=1280:720,zscale=m=709:r=tv,format=yuv420p" + UNTAGGED, H264),
    "sdr709": ("zscale=m=709:r=tv,format=yuv420p", H264),
    "fullrange": ("zscale=m=170m:r=pc,format=yuvj420p", H264),
}


def pixels(path, fmt):
    raw = subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-i", str(path), "-frames:v", "1",
                          "-pix_fmt", fmt, "-f", "rawvideo", "-"], check=True, capture_output=True).stdout
    if fmt == "rgb24":
        return [tuple(raw[(360 * 1280 + x) * 3:][:3]) for x in (320, 960)]
    chroma = 1280 * 720
    return [(raw[360 * 1280 + x], raw[chroma + 180 * 640 + x // 2], raw[chroma * 5 // 4 + 180 * 640 + x // 2])
            for x in (320, 960)]


def near(got, want, slack):
    assert all(abs(a - b) <= slack for g, w in zip(got, want) for a, b in zip(g, w)), (got, want)


@pytest.mark.parametrize("kind", SOURCES)
def test_colour_is_converted_to_bt709(tmp_path, kind):
    chain, codec = SOURCES[kind]
    source = tmp_path / "c.mp4"
    ffmpeg("-f", "lavfi", "-i", PATCHES + chain, *codec, source)
    info = media.probe(source)
    if "untagged" in kind:
        assert info["color_space"] is None and info["color_transfer"] is None
    if kind in ("hlg", "pq"):
        assert info["color_transfer"] in media.HDR
    result, proxy = proxy_of(source, tmp_path)  # verify_proxy checks the four tags
    stream = media._ffprobe(proxy, None, "-show_streams")["streams"][0]
    assert [stream[k] for k in ("color_space", "color_transfer", "color_primaries", "color_range")] == [
        "bt709", "bt709", "bt709", "tv"]
    near(pixels(proxy, "yuv420p"), (GREY, RED), 6)
    near(pixels(proxy.parent / "500.jpg", "rgb24"), ((128, 128, 128), (200, 40, 40)), 10)


def test_verify_proxy_rejects_wrong_colour_tags(tmp_path):
    _, proxy = proxy_of(make(tmp_path / "a.mp4"), tmp_path)
    retagged = tmp_path / "r.mp4"
    ffmpeg("-i", proxy, "-vf", "setparams=color_primaries=bt2020", "-c:v", "libx264", "-preset", "ultrafast", retagged)
    with pytest.raises(ApiError):
        media.verify_proxy(retagged)
