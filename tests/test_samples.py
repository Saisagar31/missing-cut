import json
import shutil
import sys
from pathlib import Path

import pytest
from PIL import ImageChops, ImageStat

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import prepare_demo  # noqa: E402
import scenes  # noqa: E402
from api import media  # noqa: E402

IDS = [i for ids in prepare_demo.PACKS.values() for i in ids]
SMALL = dict(size=(320, 180), ss=1)


def difference(a, b):
    return sum(ImageStat.Stat(ImageChops.difference(a, b)).mean) / 3


def test_registry_matches_fixtures():
    fixtures = [c["id"] for k in ("fest", "theatre")
                for c in json.loads((ROOT / "fixtures" / f"{k}.json").read_text())["clips"]]
    assert list(scenes.SCENES) == IDS == fixtures and len(set(IDS)) == 24


def test_scenes_are_distinct_moving_and_never_blank():
    firsts = {}
    for cid in IDS:
        frames = [scenes.render_frame(cid, i, **SMALL) for i in (0, 37, 74, 119)]
        for frame in frames:
            assert max(ImageStat.Stat(frame).stddev) > 15, f"{cid} has a blank frame"
        assert max(difference(a, b) for a, b in zip(frames, frames[1:])) > 1.5, f"{cid} barely moves"
        firsts[cid] = frames[1]
    for i, a in enumerate(IDS):
        for b in IDS[i + 1:]:
            assert difference(firsts[a], firsts[b]) > 4, f"{a} and {b} look alike"


@pytest.fixture
def runtime(tmp_path, monkeypatch):
    monkeypatch.setenv("MC_RUNTIME", str(tmp_path / "rt"))
    return tmp_path / "rt"


@pytest.fixture
def fake_media(monkeypatch):
    """Stands in for rendering and FFmpeg so pack bookkeeping is tested quickly."""
    built = []

    def build(clip_id, clip_dir, footage=None):
        built.append(clip_id)
        data = (clip_id + str(footage and footage["start_ms"])).encode()
        version = prepare_demo.hashlib.sha256(data).hexdigest()[:16]
        folder = clip_dir / version
        folder.mkdir(parents=True, exist_ok=True)
        for name in media.ASSETS:
            (folder / name).write_bytes(data)
        return {"media_version": version, "first_frame": 0, "frame_count": 120}

    monkeypatch.setattr(prepare_demo, "build_clip", build)
    monkeypatch.setattr(media, "verify_proxy", lambda path, cancel=None: None)
    return built


def test_rerun_is_idempotent_and_repairs_damage(runtime, fake_media):
    first = prepare_demo.build_packs(["fest", "theatre"], workers=0)
    assert len(fake_media) == 24
    assert first["packs"]["fest"]["media_kind"] == "illustration"
    fake_media.clear()
    assert prepare_demo.build_packs(["fest", "theatre"], workers=0) == first
    assert fake_media == []
    version = first["packs"]["fest"]["clips"]["C03"]["media_version"]
    (runtime / "samples" / "fest" / "C03" / version / "thumb.jpg").unlink()
    prepare_demo.build_packs(["fest"], workers=0)
    assert fake_media == ["C03"]


def private_folder(path, change=None, ids=prepare_demo.PACKS["fest"]):
    path.mkdir(exist_ok=True)
    clips = []
    for cid in ids:
        (path / f"take {cid}.mp4").write_bytes(cid.encode())
        clips.append({"file": f"take {cid}.mp4", "id": cid, "start_ms": 0, "local_clearance": True,
                      "ratings": {"clarity": 3, "stability": 4, "framing": 5}})
    data = {"version": 1, "clips": clips}
    if change:
        change(data)
    (path / "manifest.json").write_text(json.dumps(data))
    return path


@pytest.mark.parametrize("change", [
    lambda d: d["clips"].pop(),
    lambda d: d["clips"][0].update(local_clearance="yes"),
    lambda d: d["clips"][0].update(local_clearance=False),
    lambda d: d["clips"][0].pop("ratings"),
    lambda d: d["clips"][0]["ratings"].update(clarity=True),
    lambda d: d["clips"][0]["ratings"].update(framing=6),
    lambda d: d["clips"][0].update(start_ms=-1),
    lambda d: d["clips"][0].update(file="../take C01.mp4"),
    lambda d: d["clips"][0].update(file="absent.mp4"),
    lambda d: d["clips"][0].update(id="C99"),
    lambda d: d["clips"][1].update(id="C01"),
    lambda d: d["clips"][0].update(tags=["repair"]),
    lambda d: d.update(version=2),
])
def test_bad_private_manifest_is_refused(tmp_path, runtime, fake_media, change):
    with pytest.raises(prepare_demo.Refused):
        prepare_demo.build_packs(["fest"], private_folder(tmp_path / "src", change), workers=0)
    assert fake_media == [] and not (runtime / "samples" / "manifest.json").exists()


def test_folder_without_manifest_is_refused(tmp_path, runtime):
    with pytest.raises(prepare_demo.Refused):
        prepare_demo.build_packs(["fest"], tmp_path, workers=0)


def test_recordings_are_never_replaced(tmp_path, runtime, fake_media):
    source = private_folder(tmp_path / "src")
    real = prepare_demo.build_packs(["fest"], source, workers=0)["packs"]["fest"]
    assert real["media_kind"] == "recording"
    assert real["clips"]["C01"]["ratings"] == {"clarity": 3, "stability": 4, "framing": 5}
    after = prepare_demo.build_packs(["fest", "theatre"], workers=0)["packs"]
    assert after["fest"] == real and after["theatre"]["media_kind"] == "illustration"
    changed = private_folder(tmp_path / "src", lambda d: d["clips"][0].update(start_ms=500))
    with pytest.raises(prepare_demo.Refused):
        prepare_demo.build_packs(["fest"], changed, workers=0)


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg is not installed")
def test_one_real_clip_renders_and_verifies(tmp_path, monkeypatch):
    monkeypatch.setattr(scenes, "FRAMES", 120)
    entry = prepare_demo.build_clip("C10", tmp_path / "C10")
    assert entry["frame_count"] == 120 and entry["first_frame"] == 0
    assert prepare_demo.intact(tmp_path / "C10", entry)
