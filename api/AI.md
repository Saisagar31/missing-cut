# AI suggestions

Optional. With no key, or offline, nothing is sent and every shot can still be reviewed by hand.

## What leaves this computer

Only after a person sees the three stills of one shot and agrees, and only to Google Gemini:

- the three JPEG stills at 500, 2000 and 3500 ms, in that order
- the fixed instruction and the eight activity IDs (`api/vision/__init__.py`)

Never sent: the video, shot title, project name, organiser or editor notes, file names, paths, ratings or other shots.
The API key goes to Google as the login for the call. It is read from the server environment and never logged or returned.

## What must be true

1. `GEMINI_API_KEY` and `GEMINI_MODEL` are set on the server and `MC_OFFLINE` is unset, empty or `0`.
2. The shot is ready, and both its local and external permissions are on.
3. The request names this provider, the configured model, the shot's current `media_version`, exactly
   `[500, 2000, 3500]`, and `consent: true`.

The consent is written to the permission audit with the project, shot, media version, provider, model and prompt
version. All of the above is read again from the database immediately before every send, including the one retry, and
again in the transaction that stores the reply. If anything changed, nothing more is sent and the reply is dropped.

A reply is only a suggestion. It never sets a tag, note, rating or permission, and never counts towards coverage.
An unusable reply fails the job with a message to tag by hand. A stored suggestion is reused only for the same
project, shot, media version, stills, provider, model and prompt version, and only after a new consent. Withdrawing the
shot erases its stored suggestions.

Limits: stills already received by Google cannot be recalled from here. A permission removed after a send has begun
cannot stop that send. Google's own terms decide how long it keeps them, so check these before using real footage.

## Manual smoke test

Status: **NOT RUN.** The automated tests use a fake transport and are not evidence of a live reply.
Run this only with a clip whose external processing by Google has been approved for this purpose. It may cost money.

1. Choose a model ID that accepts images from Google's current model list. Do not guess one.
2. In PowerShell, from the repo root. The key is typed hidden and stays out of the command history:

   ```powershell
   $env:GEMINI_API_KEY = Read-Host "Gemini key" -MaskInput
   $env:GEMINI_MODEL = "<verified model ID>"
   Remove-Item Env:MC_OFFLINE -ErrorAction SilentlyContinue
   .venv\Scripts\python.exe -m uvicorn api.main:app --host 127.0.0.1 --port 8000
   ```

   `-MaskInput` needs PowerShell 7.
3. `GET /api/projects/{p}/provider` shows `"available": true` and your model.
4. Import the clip, look at its three stills, turn on external permission for that clip only, then request the
   suggestion from the review panel (or `POST /api/projects/{p}/clips/{c}/analysis` with the fields above).
5. Expect job status `done`, a suggestion with source `gemini`, and no change to the confirmed tags.
6. Turn external permission off and ask again. Expect `403 rights_blocked`.
7. Stop the server and run `Remove-Item Env:GEMINI_API_KEY`.

Record the date, model ID, prompt version, SDK version from `api/requirements.lock`, job status and who approved the
clip. Do not record the key, the stills or the organiser's notes. If it was not run, X01 is reported as NOT RUN.

## Evaluation template

Blank on purpose: no accuracy has been measured. Two people label each clip without seeing the suggestion, then agree.
Correct: the suggestion is one of the human tags. Wrong: it is another activity. Abstained: it is `unknown`.
Count failed jobs separately and always report the number of clips.

| Clip | Model ID | Prompt version | Independent human tags | Suggestion | Correct / wrong / abstained / failed | Observation accurate? |
|---|---|---|---|---|---|---|
| | | | | | | |

| Clips tried | Correct | Wrong | Abstained | Failed | Date | Labelled by |
|---|---|---|---|---|---|---|
| | | | | | | |
