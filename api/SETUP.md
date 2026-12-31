# Missing Cut: Windows setup (engine half)

Needs Windows, Python 3.12, FFmpeg with libx264 and ffprobe on PATH. Run from the repository root.

## Install (once, uses the internet)

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r api/requirements.lock
.\.venv\Scripts\python.exe -m pip check
```

## Prepare, check, run (offline)

```powershell
$Py = ".\.venv\Scripts\python.exe"
& $Py scripts/prepare_demo.py --set all
& $Py scripts/doctor.py
& $Py scripts/package_demo.py --illustrative-only
& $Py scripts/run_demo.py --offline              # leave running, Ctrl+C to stop
```

In a second terminal:

```powershell
$Py = ".\.venv\Scripts\python.exe"
& $Py scripts/smoke_demo.py --base-url http://127.0.0.1:8000
& $Py scripts/verify_export.py .runtime/proof/option-a.mp4
```

- `doctor.py` exit codes: 0 ready; 1 the engine half failed a check; 2 the engine half is ready but `web/dist` is not built.
- `run_demo.py` binds 127.0.0.1 only; `--port N` if 8000 is taken. It copies the prepared packs into
  `.runtime/offline-demo`, which has its own database. Re-run it after preparing or packaging again.
- Clean demo database: stop the server and delete `.runtime/offline-demo`.
- `smoke_demo.py` adds two sample projects per run. It never overwrites a proof: if `option-a.mp4`
  exists it prints the new name, and that is the file to verify.
- `package_demo.py` writes the three cuts to `.runtime/demo/` and a bundle to
  `.runtime/releases/rehearsal-<time>/`. It refuses packs that hold recordings.
- Server down: open `.runtime/demo/walkthrough.html` (or `walkthrough.html` in the bundle).
  It is precomputed, needs no server and makes no requests.
- API only, shared `.runtime`: `& $Py -m uvicorn api.main:app --host 127.0.0.1 --port 8000`

## What was actually run

On one Windows 11 laptop with Python 3.12.10 and FFmpeg 9.0.1, without `web/dist`:
`pip check`, `doctor.py` (exit 2), `package_demo.py`, `run_demo.py --offline --port 8011`,
`smoke_demo.py` (all checks passed), `verify_export.py`, and the launcher, doctor and smoke run from
inside a built bundle using this repository's `.venv`, including a restart with saved projects intact.

Not run here: the venv creation and install lines, `prepare_demo.py` (packs were already prepared),
a run with the network disconnected, the walkthrough from `file://` with video, and any second machine.

## Still needs Saisagar's web half

`npm --prefix web ci`, `npm --prefix web run build`, the browser E2E run, keyboard and playback checks
in the editor, and D01/D18 rehearsed with the UI. Until `web/dist` exists the server answers the API
and `/demo/*` only. Rebuild the bundle after the UI is built so it is included.
