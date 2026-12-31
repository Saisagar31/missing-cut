import json
import shutil
import socket
import subprocess
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "scripts"))

import common  # noqa: E402
import doctor  # noqa: E402
import package_demo  # noqa: E402
import run_demo  # noqa: E402
import smoke_demo  # noqa: E402

from api import main, routes_static  # noqa: E402


@pytest.fixture(scope="module")
def proxy(tmp_path_factory):
    path = tmp_path_factory.mktemp("lavfi") / "proxy.mp4"
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=1280x720:rate=30",
                    "-vf", "setsar=1,setparams=colorspace=bt709:color_primaries=bt709:color_trc=bt709:range=tv",
                    "-frames:v", "120", "-pix_fmt", "yuv420p", "-c:v", "libx264", "-preset", "ultrafast",
                    str(path)], check=True)
    return path


def make_packs(runtime: Path, proxy: Path, kind="illustration"):
    packs = {}
    still = runtime / "still.jpg"
    runtime.mkdir(parents=True, exist_ok=True)
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-y", "-i", str(proxy), "-frames:v", "1",
                    str(still)], check=True)
    for key, prefix in common.PACKS.items():
        clips = {}
        for n in range(1, 13):
            clip_id, version = f"{prefix}{n:02d}", f"{n:016x}"
            folder = runtime / "samples" / key / clip_id / version
            folder.mkdir(parents=True)
            for name in common.ASSETS:
                shutil.copyfile(proxy if name == "proxy.mp4" else still, folder / name)
            clips[clip_id] = {"media_version": version, "first_frame": 0, "frame_count": 120}
        packs[key] = {"media_kind": kind, "clips": clips}
    (runtime / "samples" / "manifest.json").write_text(json.dumps({"version": 1, "packs": packs}))


def fake_repo(root: Path) -> Path:
    for name in ("api/engine.py", "api/requirements.lock", "api/SETUP.md", "scripts/run_demo.py",
                 "web/dist/index.html", "web/dist/assets/app.js"):
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text("x")
    shutil.copytree(REPO / "fixtures", root / "fixtures")
    return root


def test_package_renders_three_cuts_and_leaves_private_files_out(tmp_path, proxy):
    repo, runtime = fake_repo(tmp_path / "a repo"), tmp_path / "run time"
    make_packs(runtime, proxy)
    planted = [repo / n for n in (".env", "api/.env", "api/app.sqlite3", "api/server.key", "scripts/.env",
                                  "web/dist/.env", "web/dist/.private/x.js", "web/dist/app.sqlite3",
                                  "web/dist/key.pem", "web/dist/take.mp4")]
    planted += [runtime / n for n in ("app.sqlite3", "originals/p/c/take.mp4", "media/p/c/proxy.mp4",
                                      "exports/p/j.mp4", "demo/secret.key", "samples/notes.txt",
                                      "offline-demo/app.sqlite3", "cache/x.json", ".env")]
    for path in planted:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("PLANTED-SECRET")

    package_demo.render_demo(repo, runtime)
    demo = runtime / "demo"
    assert json.loads((demo / "manifest.json").read_text()) == package_demo.MANIFEST
    edls = {c: json.loads((demo / f"{c}.edl.json").read_text()) for c in package_demo.CUTS}
    assert edls["original"]["clip_ids"] == ["C03", "C05", "C06", "C08", "C10"]
    assert edls["a"]["clip_ids"] == ["C01", "C03", "C05", "C08", "C10"]
    assert edls["b"]["clip_ids"] == ["C01", "C03", "C05", "C06", "C10"]

    dest = tmp_path / "release"
    package_demo.bundle(repo, runtime, dest)
    names = {p.relative_to(dest).as_posix() for p in dest.rglob("*") if p.is_file()}
    assert {"api/engine.py", "api/requirements.lock", "SETUP.md", "START.txt", "web/dist/assets/app.js",
            "walkthrough.html", ".runtime/demo/a.mp4", ".runtime/samples/manifest.json"} <= names
    assert not any(b"PLANTED-SECRET" in (dest / n).read_bytes() for n in names)
    assert "fixtures/expected.json" not in names
    html = (dest / "walkthrough.html").read_text(encoding="utf-8")
    assert "Precomputed walkthrough" in html and 'src=".runtime/demo/b.mp4"' in html
    assert "http://" not in html and "https://" not in html
    assert "86.4" in html and "86.8" in html and "3 of 4 priorities. Missing: reaction" in html
    with pytest.raises(FileExistsError):
        package_demo.bundle(repo, runtime, dest)


def test_package_refuses_recordings(tmp_path, proxy):
    make_packs(tmp_path, proxy, kind="recording")
    with pytest.raises(ValueError, match="not marked as illustration"):
        package_demo.render_demo(REPO, tmp_path)


def test_pack_files_and_offline_copy_stay_on_the_named_files(tmp_path, proxy):
    base, demo = tmp_path / "base", tmp_path / "demo"
    make_packs(base, proxy)
    (base / "app.sqlite3").write_text("private")
    run_demo.prepare(base, demo)
    assert (demo / "samples" / "manifest.json").is_file() and not (demo / "app.sqlite3").exists()
    manifest = base / "samples" / "manifest.json"
    data = json.loads(manifest.read_text())
    data["packs"]["fest"]["clips"]["C01"]["media_version"] = "../../../../.."
    manifest.write_text(json.dumps(data))
    with pytest.raises(ValueError, match="bad media version"):
        common.pack_files(base)
    with pytest.raises(ValueError, match="unreadable"):
        common.pack_files(tmp_path / "nowhere")


def test_doctor_tells_missing_ui_from_our_failure(tmp_path, proxy, monkeypatch, capsys):
    monkeypatch.setenv("MC_RUNTIME", str(tmp_path / "rt"))
    monkeypatch.setattr(common, "REPO", tmp_path)
    assert doctor.main() == 1
    assert "FAIL  sample packs" in capsys.readouterr().out
    make_packs(tmp_path / "rt", proxy)
    assert doctor.main() == 2
    assert "UI not built yet (Saisagar's half)" in capsys.readouterr().out


def test_launcher_refuses_a_taken_port():
    with socket.socket() as holder:
        holder.bind(("127.0.0.1", 0))
        holder.listen()
        with pytest.raises(SystemExit, match="already in use"):
            run_demo.listen(holder.getsockname()[1])


@pytest.mark.parametrize("url", ["http://example.com", "https://127.0.0.1:8000", "http://127.0.0.1.evil.test",
                                 "http://user@127.0.0.1:8000", "http://127.0.0.1:8000@evil.test",
                                 "http://10.0.0.2:8000", "http://127.0.0.1:8000/api", "file:///c:/x",
                                 "http://127.0.0.1:x"])
def test_smoke_refuses_anything_but_loopback(url):
    with pytest.raises(SystemExit):
        smoke_demo.loopback(url)


def test_smoke_never_overwrites_a_proof(tmp_path):
    first = smoke_demo.save_proof(b"one", tmp_path)
    second = smoke_demo.save_proof(b"two", tmp_path)
    assert first.name == "option-a.mp4" and second != first
    assert (first.read_bytes(), second.read_bytes()) == (b"one", b"two")


def test_static_routes(tmp_path, monkeypatch):
    monkeypatch.setenv("MC_RUNTIME", str(tmp_path / "rt"))
    dist = tmp_path / "dist"
    monkeypatch.setattr(routes_static, "DIST", dist)
    client = TestClient(main.app, base_url="http://127.0.0.1:8000")
    demo = tmp_path / "rt" / "demo"
    demo.mkdir(parents=True)
    for name in ("manifest.json", "a.mp4", "walkthrough.html", "page.json"):
        (demo / name).write_text("demo")
    (tmp_path / "rt" / "app.sqlite3").write_text("private")

    assert client.get("/demo/manifest.json").status_code == 200
    assert client.get("/demo/a.mp4", headers={"Range": "bytes=0-1"}).status_code == 206
    assert client.get("/").json()["error"]["code"] == "not_found"  # UI not built
    dist.mkdir()
    (dist / "index.html").write_text("<p>app</p>")
    (dist / "app.js").write_text("js")
    (dist / ".env").write_text("private")
    for path in ("/", "/projects/p1", "/app.js", "/demo/manifest.json"):
        assert client.get(path).status_code == 200, path
    assert client.get("/projects/p1").text == "<p>app</p>"
    for path in ("/api/nope", "/api/projects/p1/nope", "/demo/walkthrough.html", "/demo/page.json",
                 "/demo/b.mp4", "/demo/..%2fapp.sqlite3", "/demo/%2e%2e/app.sqlite3", "/missing.js",
                 "/.env", "/..%2frt%2fapp.sqlite3", "/%2e%2e/rt/app.sqlite3", "/..%5crt%5capp.sqlite3",
                 "/C:%5cWindows%5cwin.ini", "/%2f%2fhost%2fshare%2fx"):
        response = client.get(path)
        assert response.status_code == 404 and response.json()["error"]["code"] == "not_found", path
    assert client.post("/api/nope").json()["error"]["code"] == "not_found"
    assert client.post("/api/health").status_code == 405  # the web routes do not swallow API methods
