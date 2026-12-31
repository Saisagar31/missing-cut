import shutil
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from api import exports, media
from api.errors import ApiError

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "verify_export.py"
ORDERS = {"original": ["C03", "C05", "C06", "C08", "C10"],
          "a": ["C01", "C03", "C05", "C08", "C10"],
          "b": ["C01", "C03", "C05", "C06", "C10"]}
HUES = {"C01": 0, "C03": 60, "C05": 120, "C06": 180, "C08": 240, "C10": 300}


def ffmpeg(*args):
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", *map(str, args)], check=True)


def make(path, hue=0, size="1280x720", extra=""):
    vf = f"hue=h={hue},format=yuv420p,setsar=1,setparams=range=tv:colorspace=bt709:color_primaries=bt709:color_trc=bt709{extra}"
    ffmpeg("-f", "lavfi", "-i", f"testsrc2=s={size}:r=30:d=4", "-vf", vf, "-frames:v", "120",
           "-c:v", "libx264", "-preset", "ultrafast", "-crf", "21", "-movflags", "+faststart", path)
    return path


@pytest.fixture(scope="module")
def proxies(tmp_path_factory):
    root = tmp_path_factory.mktemp("proxies")
    return {i: make(root / f"{i}.mp4", hue) for i, hue in HUES.items()}


@pytest.fixture(scope="module")
def reel(proxies, tmp_path_factory):
    dest = tmp_path_factory.mktemp("reel") / "a.mp4"
    exports.render([proxies[i] for i in ORDERS["a"]], dest)
    return dest


@pytest.mark.parametrize("name", ORDERS)
def test_contract_orders_render_and_verify(proxies, tmp_path, name):
    chosen = [proxies[i] for i in ORDERS[name]]
    dest = tmp_path / "out" / f"{name}.mp4"
    exports.render(chosen, dest)
    result = exports.verify_reel(dest, chosen)
    assert (result["frames"], result["duration"], result["has_audio"]) == (600, 20.0, False)
    assert list(dest.parent.iterdir()) == [dest]


def test_playback_order_wins_over_filename_order(proxies, tmp_path):
    chosen = [proxies[i] for i in ("C10", "C01", "C08", "C03", "C05")]
    exports.render(chosen, tmp_path / "mixed.mp4")
    exports.verify_reel(tmp_path / "mixed.mp4", chosen)
    with pytest.raises(ApiError, match="does not match"):
        exports.verify_reel(tmp_path / "mixed.mp4", sorted(chosen))


@pytest.mark.parametrize("slot", range(4))
def test_wrong_order_detected(proxies, reel, slot):
    chosen = [proxies[i] for i in ORDERS["a"]]
    chosen[slot], chosen[slot + 1] = chosen[slot + 1], chosen[slot]
    with pytest.raises(ApiError, match="does not match"):
        exports.verify_reel(reel, chosen)


def test_shots_differing_only_in_one_corner_are_told_apart(tmp_path):
    box = ",drawbox=x=0:y=0:w=120:h=120:t=fill:color="
    chosen = [make(tmp_path / f"{n}.mp4", 0, extra=box + colour)
              for n, colour in enumerate(("black", "white", "red", "green", "blue"))]
    exports.render(chosen, tmp_path / "out.mp4")
    with pytest.raises(ApiError, match="does not match"):
        exports.verify_reel(tmp_path / "out.mp4", [chosen[1], chosen[0], *chosen[2:]])


def check_script(path):
    done = subprocess.run([sys.executable, str(SCRIPT), str(path)], capture_output=True, text=True)
    return done.returncode, done.stdout


def test_script_passes_a_good_reel(reel):
    code, out = check_script(reel)
    assert code == 0 and "600" in out and "FAIL" not in out


def test_truncated_file(reel, tmp_path):
    bad = tmp_path / "cut-short.mp4"
    bad.write_bytes(reel.read_bytes()[:reel.stat().st_size // 2])
    with pytest.raises(ApiError):
        exports.verify_reel(bad)
    assert check_script(bad)[0] == 1


def test_extra_audio_track(reel, tmp_path):
    bad = tmp_path / "audio.mp4"
    ffmpeg("-i", reel, "-f", "lavfi", "-i", "sine=d=20", "-map", "0:v", "-map", "1:a",
           "-c:v", "copy", "-c:a", "aac", "-shortest", bad)
    with pytest.raises(ApiError, match="no audio"):
        exports.verify_reel(bad)
    assert check_script(bad)[0] == 1


def test_wrong_size_reel(reel, tmp_path):
    bad = tmp_path / "small.mp4"
    ffmpeg("-i", reel, "-vf", "scale=640:360", "-c:v", "libx264", "-preset", "ultrafast", bad)
    with pytest.raises(ApiError, match="width"):
        exports.verify_reel(bad)
    assert check_script(bad)[0] == 1


@pytest.mark.parametrize("kind", ["corrupt", "mismatched", "missing"])
def test_bad_source_leaves_nothing(proxies, tmp_path, kind):
    bad = tmp_path / "bad.mp4"
    if kind == "corrupt":
        bad.write_bytes(proxies["C01"].read_bytes()[:5000])
    elif kind == "mismatched":
        make(bad, size="640x360")
    chosen = [proxies[i] for i in ORDERS["a"]]
    chosen[2] = bad
    out = tmp_path / "out"
    with pytest.raises(ApiError) as caught:
        exports.render(chosen, out / "x.mp4")
    assert str(tmp_path) not in caught.value.message
    assert list(out.iterdir()) == []


def test_needs_exactly_five(proxies, tmp_path):
    with pytest.raises(ApiError, match="five"):
        exports.render([proxies["C01"]] * 4, tmp_path / "x.mp4")


def test_existing_destination_is_never_replaced(proxies, tmp_path, monkeypatch):
    chosen = [proxies[i] for i in ORDERS["a"]]
    dest = tmp_path / "x.mp4"
    dest.write_bytes(b"keep me")
    with pytest.raises(ApiError, match="already exists"):
        exports.render(chosen, dest)
    # also when it appears while we are rendering
    monkeypatch.setattr(exports.os.path, "lexists", lambda _: False)
    with pytest.raises(ApiError, match="already exists"):
        exports.render(chosen, dest)
    assert dest.read_bytes() == b"keep me" and list(tmp_path.iterdir()) == [dest]


@pytest.mark.parametrize("stage", ["concat", "after_verify"])
def test_cancel_leaves_nothing(proxies, tmp_path, monkeypatch, stage):
    cancel = threading.Event()
    real_run, real_verify = media.run, exports.verify_reel
    if stage == "concat":
        def run(args, cancel=None, timeout=media.TIMEOUT):
            if "concat" in args:
                cancel.set()
            return real_run(args, cancel, timeout)
        monkeypatch.setattr(media, "run", run)
    else:
        def verify(*args):
            real_verify(*args)
            cancel.set()
        monkeypatch.setattr(exports, "verify_reel", verify)
    with pytest.raises(media.Cancelled):
        exports.render([proxies[i] for i in ORDERS["a"]], tmp_path / "x.mp4", cancel)
    assert list(tmp_path.iterdir()) == []


def test_edl_is_exact_and_private():
    clips = [{"id": i, "media_version": f"v-{i}", "first_frame": n, "frame_count": 120,
              "title": "SECRET", "note": "SECRET", "review": {"organiser_note": "SECRET"},
              "proxy_url": "/SECRET"} for n, i in enumerate(["z9", "a1", "M5", "b2", "c3", "unused"])]
    project = {"id": "p1", "name": "SECRET", "fps": 30, "target_frames": 600, "clips": clips}
    order = ["z9", "a1", "M5", "b2", "c3"]
    revision = {"id": "r2", "parent_id": "r1", "clip_ids": order, "locks": ["a1"],
                "action": {"type": "swap", "in": "c3", "out": "unused", "clip_id": None,
                           "restored_id": None},
                "media_versions": {i: f"v-{i}" for i in order}, "blocked_ids": []}
    edl = exports.build_edl(project, revision)
    assert edl == {
        "project_id": "p1", "revision": "r2", "parent": "r1", "fps": 30, "target_frames": 600,
        "clip_ids": order, "locks": ["a1"], "media_versions": {i: f"v-{i}" for i in order},
        "action": {"type": "swap", "in": "c3", "out": "unused"},
        "shots": [{"id": i, "first_frame": n, "frame_count": 120} for n, i in enumerate(order)]}
    assert "SECRET" not in str(edl)
    clips[0]["media_version"] = "changed"
    with pytest.raises(ApiError, match="changed"):
        exports.build_edl(project, revision)
