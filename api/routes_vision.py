"""Optional AI suggestion. No frame leaves this computer without a current, matching consent."""
import json
from typing import Annotated, Literal

from fastapi import APIRouter
from pydantic import BaseModel, ConfigDict, Field

from api import config, engine, jobs, store, vision
from api.errors import ApiError
from api.media import Cancelled

router = APIRouter()
PROJECT = "/api/projects/{project_id}"
EVIDENCE_MS = [500, 2000, 3500]


class AnalysisIn(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    base_version: Annotated[int, Field(ge=1)]
    request_id: Annotated[str, Field(min_length=1, max_length=100)]
    provider: Literal["gemini"]
    model_id: str
    media_version: str
    evidence_ms: list[int]
    consent: bool  # Literal[True] would also accept 1


def _authorise(conn, project_id: str, consent: dict) -> dict:
    """The clip, if exactly what was consented to may be sent right now. Every step calls this."""
    clip = store.load_clip(conn, project_id, consent["clip_id"])
    available, model_id = vision.configured()
    if not available:
        raise ApiError("provider_unavailable", "AI suggestions are not available here. Tag this clip by hand.")
    if clip["status"] == "withdrawn" or not (clip["rights"]["local"] and clip["rights"]["external"]):
        raise ApiError("rights_blocked", "Allow external processing for this shot before asking the AI.")
    if consent["model_id"] != model_id:
        raise ApiError("invalid_input", "The AI model changed. Reload and confirm again.")
    if clip["status"] != "ready" or consent["media_version"] != clip["media_version"]:
        raise ApiError("invalid_input", "These are not this shot's current stills. Reload and confirm again.")
    return clip


@router.get(PROJECT + "/provider")
def provider(project_id: str):
    with store.connect() as conn:
        store.load_project(conn, project_id)
    available, model_id = vision.configured()
    return {"available": available, "provider": "gemini", "model_id": model_id}


@router.post(PROJECT + "/clips/{clip_id}/analysis", status_code=202)
def analyse(project_id: str, clip_id: str, body: AnalysisIn):
    if body.consent is not True:
        raise ApiError("invalid_input", "Look at the three stills and agree to send them first.")
    if body.evidence_ms != EVIDENCE_MS:
        raise ApiError("invalid_input", "Consent must cover exactly the three stills at 500, 2000 and 3500 ms.")
    # The cache key as well: a stored suggestion is reused only for an identical consent.
    consent = {"clip_id": clip_id, "media_version": body.media_version, "evidence_ms": body.evidence_ms,
               "provider": body.provider, "model_id": body.model_id, "prompt_version": vision.PROMPT_VERSION}
    made = []

    def create(conn):
        _authorise(conn, project_id, consent)
        made.append(store.add_job(conn, project_id, "analysis", clip_id=clip_id, payload=consent))
        store.audit(conn, project_id, clip_id, "analysis_consent", consent | {"job_id": made[0]})
        return store.load_job(conn, project_id, made[0]), False

    _, job = store.mutate(project_id, body.request_id, body.base_version, {
        "method": "POST", "resource": f"/api/projects/{project_id}/clips/{clip_id}/analysis",
        "payload": body.model_dump(exclude={"request_id"})}, create, status=202)
    if made:  # empty on a replay
        jobs.submit(made[0])
    return job


def _cached(conn, project_id: str, consent: dict) -> dict | None:
    """The audit row holds the key, the review event holds the words, so withdrawal's redaction empties the cache."""
    for row in conn.execute("SELECT detail FROM permission_audit WHERE project_id=? AND clip_id=? "
                            "AND event='analysis_stored' ORDER BY seq DESC", (project_id, consent["clip_id"])):
        detail = json.loads(row["detail"])
        if detail["consent"] == consent:
            event = conn.execute("SELECT review FROM tag_review WHERE seq=? AND project_id=? AND clip_id=?",
                                 (detail["review_seq"], project_id, consent["clip_id"])).fetchone()
            proposal = event and json.loads(event["review"])["proposal"]
            return {field: proposal[field] for field in vision.FIELDS} if proposal else None
    return None


def _analysis_job(job_id: str, project_id: str, consent: dict, cancel) -> None:
    def may_send() -> None:
        with store.connect() as conn:
            if cancel.is_set() or store.load_job(conn, project_id, job_id)["status"] != "running":
                raise Cancelled()
            _authorise(conn, project_id, consent)

    may_send()
    with store.connect() as conn:
        fields = _cached(conn, project_id, consent)
    if fields is None:
        folder = config.clip_dir(project_id, consent["clip_id"], consent["media_version"])
        try:
            stills = [(folder / f"{ms}.jpg").read_bytes() for ms in EVIDENCE_MS]
        except OSError:
            raise ApiError("not_found", "The stills for this shot are missing. Import it again.") from None
        fields = vision.suggest(stills, engine.TAGS, may_send)

    def save(conn):
        _authorise(conn, project_id, consent)
        store.add_proposal(conn, project_id, consent["clip_id"], fields | {
            "source": "gemini", "model_id": consent["model_id"], "prompt_version": consent["prompt_version"]})
        seq = conn.execute("SELECT max(seq) FROM tag_review WHERE project_id=? AND clip_id=?",
                           (project_id, consent["clip_id"])).fetchone()[0]
        store.audit(conn, project_id, consent["clip_id"], "analysis_stored",
                    {"consent": consent, "review_seq": seq, "job_id": job_id})
        if cancel.is_set() or not store.set_job(conn, job_id, "done", "Suggestion ready. Please review it."):
            raise Cancelled()  # rolls the proposal back

    store.system_change(project_id, save)


jobs.register("analysis", _analysis_job)
