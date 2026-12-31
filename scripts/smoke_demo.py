"""Prove a running local server end to end. Creates disposable sample projects.

Exit 0 only if every check passes. Stops at the first failure.
"""
import argparse
import json
import os
import sys
import tempfile
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from urllib.parse import urlsplit

import common

DRAFT = ["C03", "C05", "C06", "C08", "C10"]
RANKING = [("C06", [], 4, 86.4), ("C05", [], 4, 85.6), ("C03", ["entry"], 4, 87.6),
           ("C10", ["award"], 3, 87.2), ("C08", ["reaction"], 3, 86.8)]


class Failed(Exception):
    pass


def check(label: str, ok: bool, detail="") -> None:
    if not ok:
        raise Failed(f"{label}{f' (got {detail})' if detail != '' else ''}")
    print("PASS ", label, flush=True)


def loopback(url: str) -> str:
    parts = urlsplit(url)
    try:
        parts.port
    except ValueError:
        sys.exit("The port in --base-url is not a number.")
    if (parts.scheme != "http" or parts.hostname not in ("127.0.0.1", "localhost")
            or "@" in parts.netloc or parts.path not in ("", "/") or parts.query or parts.fragment):
        sys.exit("Refusing --base-url: use a loopback address such as http://127.0.0.1:8000")
    return f"http://{parts.netloc}"


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


class Client:
    def __init__(self, base: str):
        self.base = base
        # no system proxy and no redirects: requests cannot leave this machine
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect)

    def raw(self, method: str, path: str, body=None) -> tuple[int, bytes]:
        if not path.startswith("/api/"):
            raise Failed("server returned a URL outside /api/")
        request = urllib.request.Request(
            self.base + path, method=method, data=None if body is None else json.dumps(body).encode(),
            headers={"Content-Type": "application/json"} if body is not None else {})
        try:
            with self.opener.open(request, timeout=120) as response:
                return response.status, response.read()
        except urllib.error.HTTPError as error:
            return error.code, error.read()
        except (urllib.error.URLError, OSError) as error:
            raise Failed(f"cannot reach {self.base}. Start it with scripts/run_demo.py --offline "
                         f"({type(error).__name__})") from None

    def call(self, method: str, path: str, body=None, expect=200) -> dict:
        status, data = self.raw(method, path, body)
        try:
            value = json.loads(data)
        except ValueError:
            value = None
        if status != expect or not isinstance(value, dict):
            code = value.get("error", {}).get("code") if isinstance(value, dict) else "not JSON"
            raise Failed(f"{method} {path} expected {expect}, got {status} {code}")
        return value


def rid() -> str:
    return str(uuid.uuid4())


class Session:
    """One project, always writing with the last state_version it saw."""

    def __init__(self, client: Client, mode: str):
        self.client = client
        self.project = client.call("POST", "/api/samples", {"request_id": rid(), "key": "fest", "mode": mode}, 201)
        self.url = f"/api/projects/{self.project['id']}"

    def write(self, method: str, path: str, expect: int, **body) -> dict:
        body = {"request_id": rid(), "base_version": self.project["state_version"], **body}
        self.project = self.client.call(method, self.url + path, body, expect)
        return self.project

    def clip(self, clip_id: str) -> dict:
        return next(c for c in self.project["clips"] if c["id"] == clip_id)

    def head(self) -> dict:
        return next(r for r in self.project["revisions"] if r["id"] == self.project["head_id"])

    def state(self) -> tuple:
        cov = self.project["coverage"]
        mean = None if cov["mean_q"] is None else round(cov["mean_q"], 1)
        return self.head()["clip_ids"], mean, cov["priority_count"]

    def swap(self, outgoing: str) -> dict:
        return self.write("POST", "/revisions", 201, operation="swap", incoming="C01", outgoing=outgoing)

    def export(self, fmt: str) -> tuple[str, bytes]:
        job = self.client.call("POST", self.url + "/exports", {
            "request_id": rid(), "base_version": self.project["state_version"],
            "revision_id": self.project["head_id"], "format": fmt, "audience": "local"}, 202)
        deadline = time.monotonic() + 180
        while job["status"] in ("queued", "running"):
            if time.monotonic() > deadline:
                raise Failed(f"{fmt} export did not finish in 180 s")
            time.sleep(0.25)
            job = self.client.call("GET", f"{self.url}/jobs/{job['id']}")
        check(f"{fmt} export job done", job["status"] == "done", f"{job['status']} {job['error_code']}")
        status, data = self.client.raw("GET", job["output_url"])
        check(f"{fmt} download", status == 200 and len(data) > 0, status)
        return job["output_url"], data

    def export_both(self, label: str, work: Path) -> tuple[Path, str]:
        """Approve the head, then check the cut list and the video against it."""
        head = self.head()
        self.write("POST", "/approve", 200, revision_id=head["id"])
        check(f"{label} approved", self.project["approved_revision_id"] == head["id"])
        _, data = self.export("edl")
        edl = json.loads(data)
        check(f"{label} EDL matches the approved cut",
              edl["clip_ids"] == head["clip_ids"] and edl["revision"] == head["id"]
              and edl["media_versions"] == {i: self.clip(i)["media_version"] for i in head["clip_ids"]}
              and (edl["fps"], edl["target_frames"]) == (30, 600)
              and [(s["id"], s["frame_count"]) for s in edl["shots"]] == [(i, 120) for i in head["clip_ids"]])
        url, data = self.export("mp4")
        video = work / f"{label}.mp4"
        video.write_bytes(data)
        proxies = []
        for clip_id in head["clip_ids"]:
            status, proxy = self.client.raw("GET", self.clip(clip_id)["proxy_url"])
            if status != 200:
                raise Failed(f"source {clip_id} not served ({status})")
            proxies.append(work / f"{label}-{clip_id}.mp4")
            proxies[-1].write_bytes(proxy)
        from api.exports import verify_reel
        report = verify_reel(video, proxies)
        check(f"{label} video verified: 600 frames, 20 s, right shot at every join", report["frames"] == 600)
        return video, url


def save_proof(data: bytes, folder: Path) -> Path:
    """option-a.mp4 if that name is free, otherwise a run-specific name. Never overwrites."""
    folder.mkdir(parents=True, exist_ok=True)
    for name in ("option-a.mp4", f"option-a-{time.strftime('%Y%m%d-%H%M%S')}-{os.getpid()}.mp4"):
        try:
            with (folder / name).open("xb") as out:
                out.write(data)
            return folder / name
        except FileExistsError:
            pass
    raise Failed("could not write a new proof file")


def run(client: Client, work: Path) -> None:
    check("health", client.call("GET", "/api/health") == {"ok": True})
    a, b = Session(client, "reviewed"), Session(client, "guided")
    check("reviewed and guided samples are new, 12 clips, no cut",
          all(len(s.project["clips"]) == 12 and s.project["head_id"] is None for s in (a, b)))
    c01 = b.clip("C01")
    check("guided C01 starts unconfirmed",
          c01["review"]["confirmed_tags"] == [] and not c01["eligible"] and c01["title"] == "Projector setup"
          and c01["review"]["proposal"]["suggestion"] == "unknown", c01["title"])
    b.write("PATCH", "/clips/C01", 200, review={
        "status": "confirmed", "confirmed_tags": ["repair"], "basis": "Organiser confirmed",
        "organiser_note": "They restored the signal before doors opened."})
    check("guided C01 reviewed as repair",
          b.clip("C01")["review"]["confirmed_tags"] == ["repair"] and b.clip("C01")["eligible"])

    for label, s in (("reviewed", a), ("guided", b)):
        s.write("POST", "/draft", 201, locked_ids=[])
        check(f"{label} draft is C03 C05 C06 C08 C10, 94.4, 3/4, repair missing",
              s.state() == (DRAFT, 94.4, 3) and s.project["coverage"]["missing"] == ["repair"], s.state())
        version = s.project["state_version"]
        options = client.call("GET", f"{s.url}/options?in=C01")["options"]
        got = [(o["outgoing"], o["lost"], o["priority_count"], round(o["mean_q"], 1)) for o in options]
        check(f"{label} options ranked C06 C05 C03 C10 C08", got == RANKING, [o[0] for o in got])
        check(f"{label} preview changed nothing", client.call("GET", s.url)["state_version"] == version)

    before = a.project["state_version"]
    body = {"request_id": rid(), "base_version": before, "operation": "swap", "incoming": "C01", "outgoing": "C06"}
    a.project = client.call("POST", a.url + "/revisions", body, 201)
    check("swap A: 86.4, 4/4", a.state() == (["C01", "C03", "C05", "C08", "C10"], 86.4, 4), a.state())
    again = client.call("POST", a.url + "/revisions", body, 201)
    check("retried swap applies once", again["state_version"] == before + 1
          and len(client.call("GET", a.url)["revisions"]) == 2, again["state_version"])
    reused = client.call("POST", a.url + "/revisions", {**body, "outgoing": "C05"}, 409)
    check("changed body under the same request_id refused", reused["error"]["code"] == "request_id_reused")
    stale = client.call("POST", a.url + "/revisions", {**body, "request_id": rid()}, 409)
    check("stale version refused", stale["error"]["code"] == "stale_version")
    b.swap("C08")
    check("swap B: 86.8, 3/4, reaction lost",
          b.state() == (["C01", "C03", "C05", "C06", "C10"], 86.8, 3)
          and b.project["coverage"]["missing"] == ["reaction"], b.state())

    swapped = a.head()["clip_ids"]
    a.write("POST", "/revisions", 201, operation="lock", clip_id="C08")
    check("lock C08", a.head()["locks"] == ["C08"])
    a.write("POST", "/revisions", 201, operation="undo")
    check("undo restores the unlocked A cut", a.head()["clip_ids"] == swapped and a.head()["locks"] == [])
    saved = a.project
    a.project = client.call("GET", a.url)
    check("reload keeps cut, history and undo",
          all(a.project[k] == saved[k] for k in ("head_id", "state_version", "revisions", "undo_target_id"))
          and a.project["undo_target_id"] is not None)

    video, download = a.export_both("A", work)
    b.export_both("B", work)
    proof = save_proof(video.read_bytes(), common.REPO / ".runtime" / "proof")
    check(f"option A saved to {proof.relative_to(common.REPO).as_posix()}", proof.is_file())

    source = a.clip("C01")["proxy_url"]
    a.write("PATCH", "/clips/C01", 200, rights={"local": False, "external": False, "public": False})
    check("withdrawing C01 clears approval", a.project["approved_revision_id"] is None
          and a.clip("C01")["status"] == "withdrawn" and a.head()["blocked_ids"] == ["C01"])
    status, _ = client.raw("GET", download)
    check("withdrawal blocks the finished download", status in (403, 404, 409), status)
    status, _ = client.raw("GET", source)
    check("withdrawal blocks the source video", status in (403, 404), status)


def main() -> None:
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--base-url", default="http://127.0.0.1:8000")
    client = Client(loopback(cli.parse_args().base_url))
    try:
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as work:
            run(client, Path(work))
    except Failed as error:
        print("FAIL ", error)
        sys.exit(1)
    except Exception as error:  # a malformed reply or a failed verification is still a failure
        print(f"FAIL  {type(error).__name__}: {getattr(error, 'message', error)}")
        sys.exit(1)
    print("All smoke checks passed.")


if __name__ == "__main__":
    main()
