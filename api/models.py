"""Strict request bodies. Unknown fields and coerced types are refused."""
from typing import Annotated, Literal, Union

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, StringConstraints, model_validator

from api.engine import TAGS


def _unique(items: list) -> list:
    if len(set(items)) != len(items):
        raise ValueError("Each item may appear only once.")
    return items


Tag = Literal[TAGS]
Tags = Annotated[list[Tag], AfterValidator(_unique)]
Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
Text = Annotated[str, StringConstraints(max_length=500)]
Id = Annotated[str, StringConstraints(min_length=1, max_length=100)]
Score = Annotated[int, Field(ge=1, le=5)]


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Creation(Strict):
    request_id: Id


class Mutation(Creation):
    base_version: Annotated[int, Field(ge=1)]


class Patch(Mutation):
    @model_validator(mode="after")
    def _has_change(self):
        if not self.model_fields_set - {"request_id", "base_version"}:
            raise ValueError("Send at least one field to change.")
        return self


class ProjectCreate(Creation):
    name: Name
    priorities: Tags
    fps: Literal[30] = 30
    target_frames: Literal[600] = 600


class SampleCreate(Creation):
    key: Literal["fest", "theatre"]
    mode: Literal["reviewed", "guided"]

    @model_validator(mode="after")
    def _guided_is_fest_only(self):
        if self.mode == "guided" and self.key != "fest":
            raise ValueError("Guided mode is available only for the festival sample.")
        return self


# Optional patch fields default to None without allowing an explicit null.
class ProjectPatch(Patch):
    name: Name = None
    priorities: Tags = None


class Ratings(Strict):
    clarity: Score
    stability: Score
    framing: Score


class Rights(Strict):
    local: bool
    external: bool
    public: bool


class ReviewWrite(Strict):
    status: Literal["pending", "unsure", "confirmed"]
    confirmed_tags: Tags
    basis: Text
    organiser_note: Text

    @model_validator(mode="after")
    def _tags_match_status(self):
        if self.status == "confirmed" and not self.confirmed_tags:
            raise ValueError("A confirmed review needs at least one activity.")
        if self.status != "confirmed" and self.confirmed_tags:
            raise ValueError("Only a confirmed review can have activities.")
        return self


class ClipPatch(Patch):
    source_order: Annotated[int, Field(ge=1, le=1_000_000)] = None
    ratings: Ratings | None = None
    rights: Rights = None
    note: Text = None
    review: ReviewWrite = None


class DraftCreate(Mutation):
    locked_ids: Annotated[list[Id], AfterValidator(_unique)]


class Swap(Mutation):
    operation: Literal["swap"]
    incoming: Id
    outgoing: Id


class LockChange(Mutation):
    operation: Literal["lock", "unlock"]
    clip_id: Id


class Undo(Mutation):
    operation: Literal["undo"]


RevisionCreate = Annotated[Union[Swap, LockChange, Undo], Field(discriminator="operation")]


class Approve(Mutation):
    revision_id: Id
