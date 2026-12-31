"""The one error type the service raises. Every code maps to one HTTP status."""

STATUS = {
    "rights_blocked": 403, "origin_blocked": 403,
    "not_found": 404,
    "stale_version": 409, "request_id_reused": 409, "not_approved": 409,
    "too_large": 413, "unsupported_media": 415,
    "insufficient_clips": 422, "invalid_choice": 422, "invalid_input": 422,
    "internal": 500,
    "provider_unavailable": 503, "sample_unavailable": 503,
}


class ApiError(Exception):
    def __init__(self, code: str, message: str, current_version: int | None = None):
        super().__init__(message)
        self.code, self.message, self.current_version = code, message, current_version
        self.status = STATUS[code]

    def body(self) -> dict:
        error = {"code": self.code, "message": self.message}
        if self.current_version is not None:
            error["current_version"] = self.current_version
        return {"error": error}
