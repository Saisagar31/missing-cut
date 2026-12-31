"""Pure selection, coverage and comparison over wire Clip dicts."""
from api.errors import ApiError

TAGS = ("repair", "entry", "welcome", "dance", "reaction", "award", "curtain", "packdown")
_WEIGHTS = {"clarity": 10, "stability": 6, "framing": 4}


def quality(ratings) -> int | None:
    if ratings is None:
        return None
    if (not isinstance(ratings, dict) or ratings.keys() != _WEIGHTS.keys()
            or any(type(v) is not int or not 1 <= v <= 5 for v in ratings.values())):
        raise ApiError("invalid_input", "Ratings need clarity, stability and framing, each a whole number from 1 to 5.")
    return sum(weight * ratings[name] for name, weight in _WEIGHTS.items())


def _valid_tags(tags) -> bool:
    return all(tag in TAGS for tag in tags) and len(set(tags)) == len(tags)


def ineligible_reason(clip) -> str | None:
    status = clip.get("status")
    if status == "withdrawn":
        return "withdrawn"
    if not (clip.get("rights") or {}).get("local"):
        return "unapproved for local use"
    if status == "failed":
        return "failed to process"
    if status != "ready":
        return "not ready"
    if clip.get("frame_count") != 120:
        return "wrong frame count"
    review = clip.get("review") or {}
    tags = review.get("confirmed_tags")
    if review.get("status") != "confirmed" or not tags:
        return "unreviewed"
    if not _valid_tags(tags):
        return "invalid activity tags"
    try:
        if quality(clip.get("ratings")) is None:
            return "unrated"
    except ApiError:
        return "invalid ratings"
    return None


def _index(clips) -> dict:
    by_id = {c["id"]: c for c in clips}
    if len(by_id) != len(clips):
        raise ApiError("invalid_input", "Each clip ID must appear once.")
    return by_id


def _sorted_ids(by_id, ids) -> list[str]:
    return sorted(ids, key=lambda i: (by_id[i]["source_order"], i))


def order(clips, ids) -> list[str]:
    by_id = _index(clips)
    if any(i not in by_id for i in ids):
        raise ApiError("invalid_choice", "That shot is not in this project.")
    return _sorted_ids(by_id, ids)


def _eligible(by_id) -> dict:
    return {i: c for i, c in by_id.items() if ineligible_reason(c) is None}


def _activities(eligible, ids) -> set:
    return {tag for i in ids if i in eligible for tag in eligible[i]["review"]["confirmed_tags"]}


def _check_priorities(priorities) -> set:
    if not _valid_tags(priorities):
        raise ApiError("invalid_input", "Priorities must be known activities, each listed once.")
    return set(priorities)


def _check_locks(locks, allowed, message) -> None:
    if len(set(locks)) != len(locks) or len(locks) > 5 or not set(locks) <= set(allowed):
        raise ApiError("invalid_choice", message)


def draft(clips, locks) -> list[str]:
    by_id = _index(clips)
    eligible = _eligible(by_id)
    _check_locks(locks, eligible, "Locks must be up to five different eligible shots. Unlock the unavailable shot and try again.")
    if len(eligible) < 5:
        raise ApiError("insufficient_clips",
                       f"A cut needs 5 eligible shots and {len(eligible)} are eligible. Approve, review and rate more shots.")
    rest = sorted((i for i in eligible if i not in locks),
                  key=lambda i: (-quality(eligible[i]["ratings"]), i))
    return _sorted_ids(by_id, [*locks, *rest[:5 - len(locks)]])


def coverage(clips, priorities, cut) -> dict:
    wanted = _check_priorities(priorities)
    by_id = _index(clips)
    eligible = _eligible(by_id)
    selected = _activities(eligible, cut)
    unselected = _sorted_ids(by_id, [i for i in eligible if i not in cut])
    other_missing = _activities(eligible, eligible) - selected - wanted
    blocked = any(i not in eligible for i in cut)
    return {
        "covered": sorted(wanted & selected),
        "missing": sorted(wanted - selected),
        "other_missing": sorted(other_missing),
        "candidates": {tag: [i for i in unselected if tag in eligible[i]["review"]["confirmed_tags"]]
                       for tag in sorted((wanted - selected) | other_missing)},
        "unresolved_ids": sorted(
            i for i, c in by_id.items()
            if (c.get("rights") or {}).get("local") and c.get("status") == "ready"
            and (c.get("review") or {}).get("status") != "confirmed"),
        "other_angle_ids": [i for i in unselected if _activities(eligible, [i]) <= selected],
        "priority_count": len(wanted & selected),
        "priority_total": len(wanted),
        "mean_q": None if blocked or not cut else sum(quality(eligible[i]["ratings"]) for i in cut) / len(cut),
    }


def compare(clips, priorities, cut, locks, incoming) -> list[dict]:
    wanted = _check_priorities(priorities)
    by_id = _index(clips)
    eligible = _eligible(by_id)
    if len(cut) != 5 or len(set(cut)) != 5 or not set(cut) <= eligible.keys():
        raise ApiError("invalid_choice", "The current cut is not playable. Make a new draft first.")
    _check_locks(locks, cut, "Locks must be different shots in the current cut.")
    if incoming not in eligible or incoming in cut:
        raise ApiError("invalid_choice", "Choose an eligible shot that is not already in the cut.")
    before = _activities(eligible, cut)
    options = []
    for outgoing in cut:
        if outgoing in locks:
            continue
        result = _sorted_ids(by_id, [i for i in cut if i != outgoing] + [incoming])
        after = _activities(eligible, result)
        lost = before - after
        total = sum(quality(eligible[i]["ratings"]) for i in result)
        options.append({
            "incoming": incoming,
            "outgoing": outgoing,
            "clip_ids": result,
            "gained": sorted(after - before),
            "lost": sorted(lost),
            "rank": [len(lost & wanted), len(lost), -total, outgoing],
            "priority_count": len(after & wanted),
            "mean_q": total / 5,
        })
    return sorted(options, key=lambda o: o["rank"])
