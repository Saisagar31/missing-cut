"""Missing Cut v1. Python 3.12, stdlib only. Run from the repository root."""
import argparse
import json
from pathlib import Path
import shlex
import subprocess
import sys
import unicodedata

ROOT = Path(__file__).resolve().parents[1]
OWN = {"saisagar": ("web/", "delivery/"),
       "venkat": ("api/", "tests/", "scripts/")}
BRANCH = {"saisagar": "feat/saisagar-editor", "venkat": "feat/venkat-engine"}
BASE = "refs/tags/mc-v1-base"
A = [
    ("Projector repair", "repair", 3, 3, 2),
    ("Entry queue", "entry", 3, 4, 3),
    ("Doors open", "entry", 5, 4, 4),
    ("Welcome", "welcome", 4, 3, 4),
    ("Dance wide", "dance", 5, 5, 5),
    ("Dance close", "dance", 5, 5, 4),
    ("Dance side", "dance", 4, 4, 5),
    ("Applause", "reaction", 5, 4, 5),
    ("Cheering", "reaction", 3, 4, 4),
    ("Trophy", "award", 5, 5, 3),
    ("Curtain call", "curtain", 4, 4, 3),
    ("Packing up", "packdown", 3, 2, 2),
]
# Proposed matched rehearsal. Its missing priority is the final bow.
B = [
    ("Cast arrives", "entry", 5, 4, 4),
    ("Cue check", "repair", 3, 4, 3),
    ("Director welcome", "welcome", 5, 5, 3),
    ("Stage left", "dance", 4, 4, 5),
    ("Ensemble", "dance", 5, 5, 5),
    ("Director reaction", "reaction", 5, 4, 5),
    ("Cast reaction", "reaction", 3, 4, 4),
    ("Solo detail", "dance", 5, 5, 4),
    ("Dress run ending", "curtain", 3, 3, 2),
    ("Notes and thanks", "welcome", 4, 3, 4),
    ("Fold backdrop", "packdown", 4, 4, 3),
    ("Clear props", "packdown", 3, 2, 2),
]

def require(ok, message):
    if not ok:
        raise SystemExit("STOP: " + message)

def dump(data):
    return json.dumps(data, indent=2, ensure_ascii=True, sort_keys=True) + "\n"

def make(name, prefix, raw, priorities, incoming):
    clips = []
    for index, (title, tag, v, s, f) in enumerate(raw, 1):
        clips.append(dict(id=f"{prefix}{index:02d}", title=title, source_order=index,
                          confirmed_tags=[tag], ratings=dict(clarity=v, stability=s, framing=f)))
    keys = [x["id"] for x in clips]
    def points(row):
        _, _, v, s, f = row
        return 10*v + 6*s + 4*f
    q = dict(zip(keys, map(points, raw)))
    tags = {c["id"]: set(c["confirmed_tags"]) for c in clips}
    def seen(ids):
        return set().union(*(tags[i] for i in ids))
    def total(ids):
        return sum(q[i] for i in ids)
    draft = sorted(sorted(keys, key=lambda k: (-q[k], k))[:5])
    p = set(priorities)
    options = []
    for out in draft:
        after = sorted((set(draft) - {out}) | {incoming})
        gain, loss = seen(after) - seen(draft), seen(draft) - seen(after)
        key = [len(loss & p), len(loss), -total(after), out]
        options.append(dict(incoming=incoming, outgoing=out, clip_ids=after,
                            gained=sorted(gain), lost=sorted(loss), rank=key,
                            priority_count=len(seen(after) & p), mean_q=total(after)/5))
    options.sort(key=lambda x: x["rank"])
    require(len(p & seen(draft)) == 3 and options[0]["priority_count"] == 4,
            "bad matched sample")
    seed = dict(key=name, fps=30, target_frames=600, priorities=priorities, clips=clips)
    gold = dict(quality=q, draft=draft, mean_q=total(draft)/5,
                missing=sorted(p-seen(draft)), incoming=incoming, options=options)
    return seed, gold

def fixtures():
    a, x = make("fest", "C", A, ["repair","dance","reaction","award"], "C01")
    b, y = make("theatre", "T", B, ["welcome","dance","reaction","curtain"], "T09")
    require(x["draft"] == ["C03","C05","C06","C08","C10"], "festival draft")
    require([z["outgoing"] for z in x["options"]] ==
            ["C06","C05","C03","C10","C08"], "wrong ranking")
    require([z["mean_q"] for z in x["options"]] ==
            [86.4,85.6,87.6,87.2,86.8], "wrong means")
    return {"fest.json": dump(a), "theatre.json": dump(b),
            "expected.json": dump({"fest": x, "theatre": y})}

def seed(write):
    target = ROOT / "fixtures"
    require(not target.is_symlink(), "fixtures symlink")
    if write:
        target.mkdir(exist_ok=True)
    for name, val in fixtures().items():
        path = target / name
        require(not path.is_symlink(), "fixture symlink")
        if write and not path.exists():
            with path.open("x", encoding="utf-8", newline="\n") as f:
                f.write(val)
        require(path.is_file() and path.read_text(encoding="utf-8") == val,
                "missing or changed " + name)
    print("OK: both fixture inputs and the independent example answers match")

def git(*args):
    return subprocess.run(["git", *args], cwd=ROOT, check=True,
                          stdout=subprocess.PIPE).stdout

def sha(ref):
    require(not ref.startswith("-"), "invalid ref")
    return git("rev-parse", "--verify", ref+"^{commit}").strip().decode("ascii")

def paths(*args):
    return {s.decode("utf-8", "strict") for s in git(*args).split(b"\0") if s}

def diff(start, end=None):
    return paths("diff", "--no-renames", "--name-only", "-z",
                 start, *([end] if end else []), "--")

def validate(who, files):
    bad = []
    for path in sorted(files):
        pieces = path.lower().split("/")
        if (not path.startswith(OWN[who]) or ".." in pieces or "\\" in path or
                any(ord(ch) < 32 for ch in path) or
                any(p in pieces for p in ("node_modules",".venv","__pycache__",
                     "playwright-report","test-results","dist",".runtime",".git")) or
                any(p.startswith(".env") and p != ".env.example" for p in pieces) or
                path.lower().endswith((".mp4",".mov",".webm",".sqlite",".sqlite3",
                                       ".db",".db-wal",".db-shm",".pem",".key"))):
            bad.append(path)
    require(not bad, who + " forbidden paths " + repr(bad))
    print("OK:", who, len(files), "changed paths")

def history(base, tip):
    git("merge-base", "--is-ancestor", base, tip)
    require(not git("rev-list", "--merges", base+".."+tip).strip(),
            "feature lane contains a merge")
    changes = set()
    for rev in git("rev-list", base+".."+tip).splitlines():
        changes |= diff(rev.decode()+"^", rev.decode())
    return changes

def scope(who):
    current = git("branch", "--show-current").decode().strip()
    require(current == BRANCH[who], "wrong branch " + repr(current))
    require(not git("ls-files", "-u"), "unmerged paths")
    files = history(sha(BASE), sha("HEAD")) | diff("HEAD")
    files |= paths("diff","--cached","--name-only","--no-renames","-z","--")
    files |= paths("ls-files","--others","--exclude-standard","-z")
    validate(who, files)
    git("diff", "--check", sha(BASE), "--")
    git("diff", "--cached", "--check")

def install_hook(who):
    scope(who)
    require((ROOT/".git").is_dir() and not (ROOT/".git").is_symlink(),
            "use a dedicated ordinary clone")
    config = subprocess.run(["git","config","--get","core.hooksPath"],
                            cwd=ROOT, capture_output=True)
    require(config.returncode == 1, "custom hooks path or Git config error")
    folder = ROOT/".git"/"hooks"
    require(not folder.is_symlink(), "hooks folder is a symlink")
    folder.mkdir(exist_ok=True)
    hook = folder/"pre-commit"
    require(not hook.exists() and not hook.is_symlink(),
            "existing hook, leave it in place and run scope manually")
    exe = shlex.quote(Path(sys.executable).as_posix())
    script = "#!/bin/sh\nexec " + exe + " tools/mc.py scope " + who + "\n"
    with hook.open("x", encoding="utf-8", newline="\n") as f:
        f.write(script)
    hook.chmod(0o755)
    print("Installed local pre-commit check for", who, "in this clone only")

def pair(left, right):
    b, l, r = sha(BASE), sha(left), sha(right)
    require(sha("refs/remotes/origin/main") == b, "main moved, review before integrating")
    a, v = history(b, l), history(b, r)
    require(diff(b,l) and diff(b,r), "empty branch")
    validate("saisagar", a)
    validate("venkat", v)
    norm = lambda s: unicodedata.normalize("NFC", s).casefold()
    names = {}
    for s in sorted(a | v):
        n = norm(s)
        require(n not in names, "case or normalisation collision " + s)
        names[n] = s
    for name in names:
        pieces = name.split("/")
        require(not any("/".join(pieces[:i]) in names for i in range(1,len(pieces))),
                "file/directory overlap " + name)
    for t in (l, r):
        git("diff","--check",b,t,"--")
    # Local dry run. This writes Git objects but does not change the working tree.
    tree = git("merge-tree","--write-tree",l,r).splitlines()[0].decode()
    print("CLEAN MERGE PREVIEW", b, l, r, tree)
    print("This checks paths and Git mergeability only. Run integration tests.")

if __name__ == "__main__":
    cli = argparse.ArgumentParser()
    sub = cli.add_subparsers(dest="action", required=True)
    sub.add_parser("seed")
    sub.add_parser("verify")
    sub.add_parser("scope").add_argument("owner", choices=OWN)
    sub.add_parser("hook").add_argument("owner", choices=OWN)
    p = sub.add_parser("pair")
    p.add_argument("saisagar_tip")
    p.add_argument("venkat_tip")
    args = cli.parse_args()
    try:
        seed(args.action == "seed")
        if args.action == "scope":
            scope(args.owner)
        if args.action == "hook":
            install_hook(args.owner)
        if args.action == "pair":
            pair(args.saisagar_tip, args.venkat_tip)
    except subprocess.CalledProcessError as e:
        print("STOP: Git check failed", e.cmd, file=sys.stderr)
        if e.stdout:
            print(e.stdout.decode("utf-8", "replace"), file=sys.stderr)
        sys.exit(1)
