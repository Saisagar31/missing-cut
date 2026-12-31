"""Render the three demo cuts and build an allow-listed offline rehearsal bundle. Illustrative packs only."""
import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from html import escape
from pathlib import Path

import common

CUTS = ("original", "a", "b")
MANIFEST = {"label": "Precomputed walkthrough",
            "cuts": [{"id": c, "url": f"/demo/{c}.mp4"} for c in CUTS]}
DEMO_FILES = ["manifest.json", "walkthrough.html",
              *(f"{c}.mp4" for c in CUTS), *(f"{c}.edl.json" for c in CUTS)]
UI_TYPES = {".html", ".js", ".css", ".json", ".svg", ".png", ".jpg", ".webp", ".ico", ".woff", ".woff2", ".txt"}
NAMES = {"original": "Original cut", "a": "Option A", "b": "Option B"}

PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; media-src 'self' file:; style-src 'unsafe-inline'; script-src 'unsafe-inline'">
<title>The Missing Cut: precomputed walkthrough</title>
<style>
:root{color-scheme:dark}
*{box-sizing:border-box}
body{margin:0;background:#081F20;color:#FBFAF4;font:16px/1.5 "DM Sans","Segoe UI",system-ui,sans-serif}
main{max-width:1200px;margin:0 auto;padding:40px 16px 64px}
h1,h2{font-family:"Space Grotesk","Segoe UI",system-ui,sans-serif;line-height:1.15;margin:0}
h1{font-size:clamp(32px,6vw,64px);letter-spacing:-.02em;max-width:14ch}
.tag{display:inline-block;background:#FFAB79;color:#081F20;font-weight:700;padding:4px 12px;border-radius:4px;margin-bottom:24px}
.lede{max-width:62ch;margin:16px 0 40px}
.cuts{display:grid;gap:24px;grid-template-columns:repeat(auto-fit,minmax(min(100%,340px),1fr))}
article{background:#183B3B;border-radius:12px;padding:16px;display:flex;flex-direction:column;gap:16px}
video{width:100%;aspect-ratio:16/9;background:#000;border-radius:8px}
ol{list-style:none;margin:0;padding:0;display:grid;gap:4px}
button{width:100%;min-height:44px;display:flex;gap:12px;align-items:center;text-align:left;font:inherit;color:inherit;background:#081F20;border:2px solid transparent;border-radius:8px;padding:8px 12px;cursor:pointer}
button:hover{border-color:#B7EFD6}
:focus-visible{outline:3px solid #FFAB79;outline-offset:2px}
time{font-family:"DM Mono",Consolas,monospace;color:#B7EFD6}
.new{border-color:#B7EFD6}
.new b{margin-left:auto;color:#B7EFD6}
dl{margin:0;background:#FBFAF4;color:#081F20;border-radius:8px;padding:16px;display:grid;grid-template-columns:auto 1fr;gap:8px 16px;margin-top:auto}
dt{font-weight:700}
dd{margin:0}
footer{margin-top:40px;max-width:62ch}
</style></head><body><main>
<p class="tag">Precomputed walkthrough</p>
<h1>Who made the show possible?</h1>
<p class="lede">Three twenty-second cuts of the same illustrative festival footage, rendered in advance. Bringing back the projector repair costs something either way. Choose a shot to replay from its start.</p>
<div class="cuts">
<!--cards-->
</div>
<footer><p>Illustrative footage, not a real event. An activity count cannot measure whose contribution matters most. Q is a subjective rating of clarity, stability and framing.</p></footer>
</main>
<script>
document.addEventListener("play", e => {
  for (const v of document.querySelectorAll("video")) if (v !== e.target) v.pause();
}, true);
document.addEventListener("click", e => {
  const b = e.target.closest("button[data-at]");
  if (!b) return;
  const v = b.closest("article").querySelector("video");
  v.currentTime = Number(b.dataset.at);
  v.play().catch(() => v.focus());
});
</script></body></html>
"""


def page(cuts: list[dict], prefix: str = "") -> str:
    """cuts: {id, slots: [(title, is_new)], covered, total, missing, lost, removed, mean_q}"""
    cards = []
    for cut in cuts:
        name = NAMES[cut["id"]]
        slots = "".join(
            f'<li><button type="button" data-at="{n * 4}"{" class=\"new\"" if new else ""}>'
            f"<time>0:{n * 4:02d}</time> {escape(title)}{'<b>Added</b>' if new else ''}</button></li>"
            for n, (title, new) in enumerate(cut["slots"]))
        facts = {
            "Coverage": f"{cut['covered']} of {cut['total']} priorities"
                        + (f". Missing: {', '.join(cut['missing'])}" if cut["missing"] else ""),
            "Last shot lost": ", ".join(cut["lost"]) or "None",
            "Shot removed": cut["removed"] or "None",
            "Mean Q": f"{cut['mean_q']:.1f}",
        }
        cards.append(
            f'<article><h2>{name}</h2><video controls muted playsinline preload="metadata" '
            f'src="{prefix}{cut["id"]}.mp4" aria-label="{name}, 20 seconds, silent"></video>'
            f"<ol>{slots}</ol><dl>"
            + "".join(f"<dt>{k}</dt><dd>{escape(v)}</dd>" for k, v in facts.items()) + "</dl></article>")
    return PAGE.replace("<!--cards-->", "\n".join(cards))


def illustrative_manifest(runtime: Path) -> tuple[dict, list[Path]]:
    manifest, files = common.pack_files(runtime)
    real = [key for key, pack in manifest["packs"].items() if pack.get("media_kind") != "illustration"]
    if real:
        raise ValueError(f"refusing to package: pack {', '.join(real)} is not marked as illustration")
    return manifest, files


def render_demo(repo: Path, runtime: Path) -> None:
    """Write .runtime/demo through the real engine and exporter."""
    from api import engine, exports

    pack = illustrative_manifest(runtime)[0]["packs"]["fest"]["clips"]
    seed = json.loads((repo / "fixtures" / "fest.json").read_text(encoding="utf-8"))
    clips = [{**c, **{k: pack[c["id"]][k] for k in ("media_version", "first_frame", "frame_count")},
              "status": "ready", "rights": {"local": True},
              "review": {"status": "confirmed", "confirmed_tags": c["confirmed_tags"]}} for c in seed["clips"]]
    by_id = {c["id"]: c for c in clips}
    original = engine.draft(clips, [])
    options = engine.compare(clips, seed["priorities"], original, [], "C01")
    chosen = {"original": (original, None), "a": (options[0]["clip_ids"], options[0]),
              "b": (options[-1]["clip_ids"], options[-1])}
    project = {"id": "sample-fest", "fps": seed["fps"], "target_frames": seed["target_frames"], "clips": clips}

    demo = runtime / "demo"
    demo.mkdir(parents=True, exist_ok=True)
    cards = []
    with tempfile.TemporaryDirectory(dir=demo, ignore_cleanup_errors=True) as tmp:
        work = Path(tmp)
        for cut_id, (ids, option) in chosen.items():
            action = {"type": "draft"} if option is None else {
                "type": "swap", "in": option["incoming"], "out": option["outgoing"]}
            revision = {"id": cut_id, "parent_id": None if option is None else "original", "clip_ids": ids,
                        "locks": [], "action": action,
                        "media_versions": {i: by_id[i]["media_version"] for i in ids}}
            edl = exports.build_edl(project, revision)
            (work / f"{cut_id}.edl.json").write_text(json.dumps(edl, indent=2), encoding="utf-8")
            proxies = [runtime / "samples" / "fest" / i / by_id[i]["media_version"] / "proxy.mp4" for i in ids]
            exports.render(proxies, work / f"{cut_id}.mp4")
            exports.verify_reel(work / f"{cut_id}.mp4", proxies)
            cover = engine.coverage(clips, seed["priorities"], ids)
            cards.append({"id": cut_id, "covered": cover["priority_count"], "total": cover["priority_total"],
                          "missing": cover["missing"], "mean_q": cover["mean_q"],
                          "slots": [(by_id[i]["title"], bool(option) and i == option["incoming"]) for i in ids],
                          "lost": option["lost"] if option else [],
                          "removed": by_id[option["outgoing"]]["title"] if option else None})
        (work / "manifest.json").write_text(json.dumps(MANIFEST), encoding="utf-8")
        (work / "walkthrough.html").write_text(page(cards), encoding="utf-8")
        (work / "page.json").write_text(json.dumps(cards), encoding="utf-8")
        # everything verified before anything replaces the previous walkthrough
        for name in [*DEMO_FILES, "page.json"]:
            os.replace(work / name, demo / name)


def release_files(repo: Path, runtime: Path) -> list[tuple[Path, str]]:
    """(source, path inside the bundle). Anything not named by a pattern here is left out."""
    code = [*(repo / "api").rglob("*.py"), *(repo / "scripts").glob("*.py"),
            repo / "api" / "requirements.lock",
            *(repo / "api" / n for n in ("SETUP.md", "AI.md", "MEDIA.md")),
            *(repo / "fixtures" / f"{key}.json" for key in common.PACKS)]
    dist = repo / "web" / "dist"
    code += [f for f in dist.rglob("*") if f.suffix.lower() in UI_TYPES
             and not any(p.startswith(".") for p in f.relative_to(dist).parts)]
    pairs = [(f, f.relative_to(repo).as_posix()) for f in code]
    pairs += [(repo / "api" / "SETUP.md", "SETUP.md")]
    media = [*illustrative_manifest(runtime)[1], *(Path("practice", f"{n:02d}.mp4") for n in range(1, 4)),
             *(Path("demo", n) for n in DEMO_FILES)]
    pairs += [(runtime / f, f".runtime/{f.as_posix()}") for f in media]
    return [(source, name) for source, name in pairs if source.is_file() and not source.is_symlink()]


def start_notes() -> str:
    ffmpeg = subprocess.run(["ffmpeg", "-version"], capture_output=True, text=True).stdout.split()[2]
    return f"""The Missing Cut: offline rehearsal bundle (illustrative footage only)

Built with Python {sys.version.split()[0]} and FFmpeg {ffmpeg}. Not tested on another machine.
Copy this folder somewhere short, such as C:\\demo. Browsers cannot open videos whose full
path is longer than 259 characters.
Needs Python 3.12 and FFmpeg with libx264 on PATH. Installing the locked packages needs
internet access once; nothing after that does.

  py -3.12 -m venv .venv
  .venv\\Scripts\\python.exe -m pip install -r api\\requirements.lock
  .venv\\Scripts\\python.exe scripts\\doctor.py
  .venv\\Scripts\\python.exe scripts\\run_demo.py --offline

Second terminal: .venv\\Scripts\\python.exe scripts\\smoke_demo.py
Clean demo database: stop the server and delete the .runtime\\offline-demo folder.
Server unavailable: open walkthrough.html (precomputed, no server needed).
Web UI included: {"yes" if (common.REPO / "web" / "dist" / "index.html").is_file() else "no, web/dist was not built"}.
"""


def bundle(repo: Path, runtime: Path, dest: Path) -> int:
    pairs = release_files(repo, runtime)
    dest.mkdir(parents=True)  # fails rather than mixing into an earlier release
    for source, name in pairs:
        (dest / name).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, dest / name)
    cards = json.loads((runtime / "demo" / "page.json").read_text(encoding="utf-8"))
    (dest / "walkthrough.html").write_text(page(cards, ".runtime/demo/"), encoding="utf-8")
    (dest / "START.txt").write_text(start_notes(), encoding="utf-8")
    return len(pairs) + 2


def main() -> None:
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--illustrative-only", action="store_true", required=True,
                     help="required: recordings of people are never packaged")
    cli.parse_args()
    from api import config
    from api.errors import ApiError

    runtime = config.runtime()
    dest = runtime / "releases" / f"rehearsal-{time.strftime('%Y%m%d-%H%M%S')}"
    try:
        render_demo(common.REPO, runtime)
        count = bundle(common.REPO, runtime, dest)
    except (ValueError, ApiError) as error:
        sys.exit(f"Packaging failed: {error}")
    except OSError as error:
        sys.exit(f"Packaging failed: {type(error).__name__} on {Path(error.filename or '?').name}")
    print(f"Demo cuts rendered and verified: {', '.join(CUTS)}")
    print(f"Bundle ready ({count} files): {dest}")


if __name__ == "__main__":
    main()
