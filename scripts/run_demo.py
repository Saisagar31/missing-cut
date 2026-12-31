"""Start the offline demo on 127.0.0.1 with its own database under .runtime/offline-demo."""
import argparse
import os
import shutil
import socket
import sys
from pathlib import Path

import common


def prepare(base: Path, demo: Path) -> None:
    """Copy only the named sample, practice and walkthrough files into the demo runtime."""
    _, files = common.pack_files(base)
    files += [Path("practice", f"{n:02d}.mp4") for n in range(1, 4)]
    files += [Path("demo", n) for n in ("manifest.json", "original.mp4", "a.mp4", "b.mp4")]
    for file in files:
        if (base / file).is_file():
            (demo / file).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(base / file, demo / file)


def listen(port: int) -> socket.socket:
    """Loopback only. Exits with a clear message when something already answers there."""
    with socket.socket() as probe:
        probe.settimeout(1)
        taken = probe.connect_ex(("127.0.0.1", port)) == 0
    sock = socket.socket()
    if os.name != "nt":  # on Windows this option would let us steal a live port
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    if not taken:
        try:
            sock.bind(("127.0.0.1", port))
            return sock
        except OSError:
            pass
    sock.close()
    sys.exit(f"Port {port} on 127.0.0.1 is already in use. Close the other server "
             f"(netstat -ano | findstr :{port}) or pass --port with a free one.")


def main() -> None:
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--offline", action="store_true", required=True,
                     help="required: no external processing, separate demo database")
    cli.add_argument("--port", type=int, default=8000)
    args = cli.parse_args()

    from api import config
    base = config.runtime()
    demo = base / "offline-demo"
    sock = listen(args.port)
    try:
        prepare(base, demo)
    except (ValueError, OSError) as error:
        sys.exit(f"Cannot prepare the demo: {error if isinstance(error, ValueError) else type(error).__name__}")
    os.environ["MC_RUNTIME"] = str(demo)
    os.environ["MC_OFFLINE"] = "1"
    for name in ("GEMINI_API_KEY", "GEMINI_MODEL"):
        os.environ.pop(name, None)

    import uvicorn

    from api.main import app

    url = f"http://127.0.0.1:{args.port}"
    print("Offline demo. External processing is off. Data: .runtime/offline-demo")
    if (common.REPO / "web" / "dist" / "index.html").is_file():
        print(f"Open {url}")
    else:
        print(f"API only: the UI is not built yet (web/dist). Health check: {url}/api/health")
    print("Stop with Ctrl+C.", flush=True)
    uvicorn.Server(uvicorn.Config(app, log_level="warning")).run(sockets=[sock])


if __name__ == "__main__":
    main()
