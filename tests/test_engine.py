import json
from itertools import combinations
from pathlib import Path

import pytest

from api import engine
from api.errors import ApiError

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"
EXPECTED = json.loads((FIXTURES / "expected.json").read_text(encoding="utf-8"))


def wire(cid, order, tags, ratings=(3, 3, 3), **extra):
    clip = {
        "id": cid, "source_order": order, "status": "ready", "frame_count": 120,
        "rights": {"local": True, "external": False, "public": False},
        "review": {"status": "confirmed" if tags else "pending", "confirmed_tags": list(tags)},
        "ratings": None if ratings is None else dict(zip(("clarity", "stability", "framing"), ratings)),
    }
    return {**clip, **extra}


def pack(key):
    data = json.loads((FIXTURES / f"{key}.json").read_text(encoding="utf-8"))
    clips = [wire(c["id"], c["source_order"], c["confirmed_tags"],
                  tuple(c["ratings"][n] for n in ("clarity", "stability", "framing")))
             for c in data["clips"]]
    return clips, data["priorities"]


def code_of(fn, *args):
    with pytest.raises(ApiError) as error:
        fn(*args)
    return error.value.code


@pytest.mark.parametrize("key", ["fest", "theatre"])
def test_sample_matches_expected(key):
    clips, priorities = pack(key)
    want = EXPECTED[key]
    assert {c["id"]: engine.quality(c["ratings"]) for c in clips} == want["quality"]
    cut = engine.draft(clips, [])
    assert cut == want["draft"]
    cover = engine.coverage(clips, priorities, cut)
    assert cover["missing"] == want["missing"] and cover["mean_q"] == want["mean_q"]
    assert cover["priority_count"] == 3 and cover["priority_total"] == 4
    assert engine.compare(clips, priorities, cut, [], want["incoming"]) == want["options"]


def test_festival_coverage_in_full():
    clips, priorities = pack("fest")
    assert engine.coverage(clips, priorities, engine.draft(clips, [])) == {
        "covered": ["award", "dance", "reaction"],
        "missing": ["repair"],
        "other_missing": ["curtain", "packdown", "welcome"],
        "candidates": {"curtain": ["C11"], "packdown": ["C12"], "repair": ["C01"], "welcome": ["C04"]},
        "unresolved_ids": [],
        "other_angle_ids": ["C02", "C07", "C09"],
        "priority_count": 3, "priority_total": 4, "mean_q": 94.4,
    }


def test_every_festival_swap_against_independent_oracle():
    """The oracle uses only the fixture JSON: no production quality, coverage or ranking code."""
    data = json.loads((FIXTURES / "fest.json").read_text(encoding="utf-8"))
    raw = {c["id"]: c for c in data["clips"]}
    wanted = data["priorities"]
    clips, priorities = pack("fest")

    def q(i):
        r = raw[i]["ratings"]
        return 10 * r["clarity"] + 6 * r["stability"] + 4 * r["framing"]

    def tags(ids):
        found = []
        for i in ids:
            found += [t for t in raw[i]["confirmed_tags"] if t not in found]
        return set(found)

    def in_order(ids):
        return [i for i in sorted(raw, key=lambda i: raw[i]["source_order"]) if i in ids]

    sets = swaps = 0
    for chosen in combinations(sorted(raw), 5):
        sets += 1
        cut = in_order(chosen)
        for incoming in (i for i in raw if i not in chosen):
            keys = {}
            for out in cut:
                result = (set(cut) - {out}) | {incoming}
                lost = tags(cut) - tags(result)
                keys[out] = (sum(1 for t in lost if t in wanted), len(lost), -sum(q(i) for i in result), out)
            options = engine.compare(clips, priorities, cut, [], incoming)
            assert [o["outgoing"] for o in options] == sorted(keys, key=keys.get)
            for o in options:
                swaps += 1
                out, new = o["outgoing"], o["clip_ids"]
                assert new == in_order((set(cut) - {out}) | {incoming})
                assert in_order((set(new) - {incoming}) | {out}) == cut  # reconstruction
                assert len(new) * 120 == 600
                assert o["gained"] == sorted(tags(new) - tags(cut))
                assert o["lost"] == sorted(tags(cut) - tags(new))
                assert not set(o["gained"]) & set(o["lost"])
                assert o["rank"] == list(keys[out])
                assert o["priority_count"] == len(tags(new) & set(wanted))
                assert o["mean_q"] == -keys[out][2] / 5
                back = next(b for b in engine.compare(clips, priorities, new, [], out)
                            if b["outgoing"] == incoming)  # reversibility
                assert back["clip_ids"] == cut
                assert (back["gained"], back["lost"]) == (o["lost"], o["gained"])
    assert (sets, swaps) == (792, 27720)
    print(f"\nbrute force: {sets} sets x 7 incoming x 5 removals = {swaps} swaps checked")


def test_tied_q_breaks_on_id_and_order_uses_source_order():
    clips = [wire(i, n, ["dance"]) for n, i in enumerate("GFEDCBA", 1)]
    assert engine.draft(clips, []) == list("EDCBA")
    options = engine.compare(clips, [], list("EDCBA"), [], "F")
    assert [o["outgoing"] for o in options] == list("ABCDE")
    same = [wire("b", 1, ["dance"]), wire("a", 1, ["dance"])]
    assert engine.order(same, ["b", "a"]) == ["a", "b"]


def test_multi_tag_last_occurrence():
    clips = [wire("A", 1, ["repair", "award"])] + [wire(i, n, ["dance"]) for n, i in enumerate("BCDEF", 2)]
    options = engine.compare(clips, ["award"], list("ABCDE"), [], "F")
    assert options[-1]["outgoing"] == "A"
    assert options[-1]["lost"] == ["award", "repair"] and options[-1]["rank"][:2] == [1, 2]
    assert all(o["lost"] == [] for o in options[:-1])


def test_no_priorities_ranks_by_activities_then_q():
    clips, _ = pack("fest")
    cut = engine.draft(clips, [])
    options = engine.compare(clips, [], cut, [], "C01")
    assert [o["outgoing"] for o in options] == ["C06", "C05", "C03", "C10", "C08"]
    cover = engine.coverage(clips, [], cut)
    assert (cover["covered"], cover["missing"], cover["priority_total"]) == ([], [], 0)


def test_locks():
    clips, priorities = pack("fest")
    cut = engine.draft(clips, [])
    assert engine.compare(clips, priorities, cut, cut, "C01") == []
    assert engine.compare(clips, priorities, cut, ["C06"], "C01")[0]["outgoing"] == "C05"
    assert engine.draft(clips, ["C01", "C12"]) == ["C01", "C05", "C06", "C08", "C12"]
    assert engine.draft(clips, cut) == cut
    for bad in (["C99"], ["C01", "C01"], ["C01", "C02", "C03", "C04", "C05", "C06"]):
        assert code_of(engine.draft, clips, bad) == "invalid_choice"
    for bad in (["C01"], ["C03", "C03"]):
        assert code_of(engine.compare, clips, priorities, cut, bad, "C02") == "invalid_choice"


def test_bad_choices_and_input():
    clips, priorities = pack("fest")
    cut = engine.draft(clips, [])
    for incoming in ("C03", "C99"):
        assert code_of(engine.compare, clips, priorities, cut, [], incoming) == "invalid_choice"
    for bad_cut in ([], cut[:4], cut[:4] + cut[:1], cut[:4] + ["C99"]):
        assert code_of(engine.compare, clips, priorities, bad_cut, [], "C01") == "invalid_choice"
    for bad in (["fireworks"], ["dance", "dance"]):
        assert code_of(engine.coverage, clips, bad, cut) == "invalid_input"
        assert code_of(engine.compare, clips, bad, cut, [], "C01") == "invalid_input"
    assert code_of(engine.draft, clips + clips[:1], []) == "invalid_input"
    assert code_of(engine.order, clips, ["C99"]) == "invalid_choice"


@pytest.mark.parametrize("ratings", [(True, 3, 3), (0, 3, 3), (6, 3, 3), (3.0, 3, 3), ("3", 3, 3), (3, 3)])
def test_bad_ratings_rejected(ratings):
    clip = wire("A", 1, ["dance"], ratings)
    assert code_of(engine.quality, clip["ratings"]) == "invalid_input"
    assert engine.ineligible_reason(clip) == "invalid ratings"


@pytest.mark.parametrize("change,reason", [
    ({"status": "withdrawn"}, "withdrawn"),
    ({"rights": {"local": False}}, "unapproved for local use"),
    ({"status": "failed"}, "failed to process"),
    ({"status": "processing"}, "not ready"),
    ({"frame_count": 119}, "wrong frame count"),
    ({"review": {"status": "unsure", "confirmed_tags": []}}, "unreviewed"),
    ({"review": {"status": "confirmed", "confirmed_tags": ["unknown"]}}, "invalid activity tags"),
    ({"review": {"status": "confirmed", "confirmed_tags": ["dance", "dance"]}}, "invalid activity tags"),
    ({"ratings": None}, "unrated"),
])
def test_ineligible_reasons(change, reason):
    assert engine.ineligible_reason(wire("A", 1, ["dance"])) is None
    assert engine.ineligible_reason(wire("A", 1, ["dance"], **change)) == reason


def test_four_eligible_clips_is_a_shortage():
    clips = [wire(i, n, ["dance"]) for n, i in enumerate("ABCD", 1)] + [wire("E", 5, [])]
    with pytest.raises(ApiError) as error:
        engine.draft(clips, [])
    assert error.value.code == "insufficient_clips" and "4 are eligible" in error.value.message


def test_empty_blocked_and_unresolved_coverage():
    clips, priorities = pack("fest")
    empty = engine.coverage(clips, priorities, [])
    assert (empty["covered"], empty["mean_q"], empty["other_angle_ids"]) == ([], None, [])
    assert empty["missing"] == ["award", "dance", "reaction", "repair"]

    cut = engine.draft(clips, [])
    clips[0]["review"] = {"status": "pending", "confirmed_tags": []}  # C01: only repair source
    clips[9]["rights"] = {"local": False}                            # C10: selected, only award source
    blocked = engine.coverage(clips, priorities, cut)
    assert blocked["mean_q"] is None
    assert blocked["missing"] == ["award", "repair"]
    assert blocked["candidates"]["award"] == [] and blocked["candidates"]["repair"] == []
    assert blocked["unresolved_ids"] == ["C01"]
