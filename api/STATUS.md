# Engine status

Owner Venkat / phases V1 to V6 / `feat/venkat-engine` / checked base: `mc-v1-base` = `9edef9e3ca8ad8975ef5dcf10a400b2caa13a771`. Built on a local copy of that baseline (contract, fixtures and helper identical), then moved here.

**Outcome: V1 to V4 PASS. V5 PASS with fake replies, live call NOT RUN. V6 PASS for the engine half, PARTIAL overall (no UI to serve yet).**

## Observed
| Check | Command | Result |
|---|---|---|
| All tests | `.venv\Scripts\python.exe -m pytest -q tests` (run in five parallel groups) | 557 passed |
| Engine against a separate implementation | 4,000 random projects | 10,109 swaps agree, plus the 27,720 in `tests/test_engine.py` |
| Fresh install | bundle copied to a new folder, new `.venv`, `api/requirements.lock`, `pip check` | no broken requirements |
| Doctor | `scripts/doctor.py` in that folder | engine ready; exit 2 because `web/dist` is missing |
| Offline journey | `scripts/run_demo.py --offline --port 8021`, then `scripts/smoke_demo.py --base-url ...` | 36 of 36 checks, exit 0 |
| Withdrawal during a real render | 12 attempts on the live server, all while rendering | nothing reachable, no files left, slowest reply 0.13 s |
| Outside connections while serving | `netstat` for the server process | 0 |
| Stand-alone walkthrough | headless Chrome over `file://` | original, A and B play, one at a time |
| Ownership | `py -3.12 tools/mc.py scope venkat` | OK |

## Acceptance rows (section 8)
- Engine side passes: D01, D03, D04, D06, D07, D09, D10, D11, D12, D13, D14, D15. "Both" rows still need the UI in I1.
- D18: PARTIAL. Not rehearsed on the presentation laptop with the internet unplugged.
- X01 live Gemini: NOT RUN. Needs a key, a model name and permission for three specific frames.
- X02 real footage: NOT RUN. All 24 clips are illustrations.

## Known limits
- No file from a real phone has been imported. HDR was tested with generated clips only.
- Withdrawing a clip in a project does not remove it from a `--source-dir` pack or from copies already downloaded. See `MEDIA.md`.
- Undo refuses, and does not skip, a cut that uses a withdrawn shot. Make a new draft.
- Browsers cannot open files whose full path passes 259 characters. Keep the bundle in a short folder.
- Guided mode is refused for real footage, because its saved observation describes the drawing.
- Error code `method_not_allowed` (405) is not in the contract's list.

## Handoff
Next: Saisagar builds the client against `api/examples/` (tested requests and responses), then I1 on a third clone. Setup steps are in `api/SETUP.md`.
