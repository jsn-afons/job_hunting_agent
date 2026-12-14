from __future__ import annotations

import math
from datetime import UTC, datetime, timedelta
from typing import Any

from jobhunt.plan import parse_plan
from jobhunt.rank import rank

NOW = datetime(2026, 11, 26, 12, 0, tzinfo=UTC)


def plan(nodes: list[dict[str, Any]], **extra: Any):
    return parse_plan({"version": 1, "nodes": nodes, **extra})


def node(node_id: str, phrases: list[str], weight: float = 1) -> dict[str, Any]:
    return {"id": node_id, "weight": weight, "phrases": phrases}


def job(job_id: int, title: str = "", description: str = "", **fields: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "id": job_id,
        "title": title,
        "description": description,
        "location": None,
        "remote": None,
        "posted_at": None,
        "first_seen": "2026-11-25T00:00:00Z",
        "state": "found",
    }
    return {**base, **fields}


def idf(n: int, df: int) -> float:
    return math.log((n + 1) / (df + 1)) + 1


def test_r2_rare_phrase_beats_common_phrase() -> None:
    jobs = [
        job(1, description="python"),
        job(2, description="python rust"),
        job(3, description="python"),
    ]
    p = plan([node("common", ["python"]), node("rare", ["rust"])])
    result = rank(jobs, p, now=NOW)
    assert [r.job_id for r in result] == [2, 1, 3]
    assert result[0].score == round(idf(3, 3) + idf(3, 1), 4)
    # one job with only the rare phrase beats one with only the common phrase
    only_rare = rank(
        [
            job(1, description="rust"),
            job(2, description="python"),
            job(3, description="python"),
            job(4, description="python"),
        ],
        p,
        now=NOW,
    )
    assert only_rare[0].job_id == 1


def test_r2_title_match_beats_description_match() -> None:
    jobs = [job(1, "Gardener", "we want a python person"), job(2, "Python developer", "")]
    result = rank(jobs, plan([node("py", ["python"])]), now=NOW)
    assert [r.job_id for r in result] == [2, 1]
    assert result[0].score == round(2 * idf(2, 2), 4)
    assert result[1].score == round(idf(2, 2), 4)


def test_r3_best_phrase_per_node_only() -> None:
    p = plan([node("py", ["python", "django", "fastapi"], weight=2)])
    jobs = [
        job(1, description="python django fastapi"),  # all three phrases
        job(2, description="fastapi"),  # only the rarest (best) phrase
        job(3, description="python"),
        job(4, description="django"),
        job(5, description="python django"),
    ]
    scores = {r.job_id: r.score for r in rank(jobs, p, now=NOW)}
    assert scores[1] == scores[2] == round(2 * idf(5, 2), 4)
    assert scores[1] > scores[5]  # the two common phrases together score no more than one


def test_r3_repeating_a_word_does_not_help() -> None:
    p = plan([node("py", ["python"])])
    result = rank([job(1, description="python"), job(2, description="python " * 50)], p, now=NOW)
    assert result[0].score == result[1].score


def test_r4_demote_halves_score() -> None:
    p = plan([node("py", ["python"])], demote=[{"phrase": "senior staff", "factor": 0.5}])
    jobs = [job(1, "Python engineer"), job(2, "Senior Staff Python engineer")]
    result = {r.job_id: r.score for r in rank(jobs, p, now=NOW)}
    assert result[2] == round(result[1] / 2, 4)
    # a demote phrase only in the description does nothing
    again = rank([job(3, "Python engineer", "senior staff")], p, now=NOW)
    assert again[0].score == result[1]


def test_r4_exclude_title_uses_word_boundary() -> None:
    p = plan([node("py", ["python"])], filters={"exclude_title": ["intern"]})
    jobs = [job(1, "Python Intern"), job(2, "Python Internal tools engineer"), job(3, "Python dev")]
    assert [r.job_id for r in rank(jobs, p, now=NOW)] == [2, 3]


def test_r4_locations_and_remote() -> None:
    p = plan([node("py", ["python"])], filters={"locations": ["New York", "Remote"]})
    jobs = [
        job(1, "Python", location="New York, NY"),
        job(2, "Python", location="Berlin"),
        job(3, "Python", location="Anywhere", remote=True),
        job(4, "Python", location="Austin", remote=False),
        job(5, "Python", location=None, remote=True),
        job(6, "Python", location=None, remote=None),
    ]
    assert sorted(r.job_id for r in rank(jobs, p, now=NOW)) == [1, 3, 5]
    only_ny = plan([node("py", ["python"])], filters={"locations": ["york"]})
    assert [r.job_id for r in rank(jobs, only_ny, now=NOW)] == [1]


def test_r4_max_age_with_posted_at_and_first_seen_fallback() -> None:
    p = plan([node("py", ["python"])], filters={"max_age_days": 30})
    old = (NOW - timedelta(days=31)).strftime("%Y-%m-%dT%H:%M:%SZ")
    new = (NOW - timedelta(days=29)).strftime("%Y-%m-%dT%H:%M:%SZ")
    jobs = [
        job(1, "Python", posted_at=old, first_seen=new),  # posted_at wins: too old
        job(2, "Python", posted_at=new, first_seen=old),  # posted_at wins: fresh
        job(3, "Python", posted_at=None, first_seen=new),  # fallback: fresh
        job(4, "Python", posted_at=None, first_seen=old),  # fallback: too old
        job(5, "Python", posted_at=None, first_seen=None),  # undated: dropped
        job(6, "Python", posted_at="garbage", first_seen="garbage"),
    ]
    assert sorted(r.job_id for r in rank(jobs, p, now=NOW)) == [2, 3]


def test_r4_idf_uses_the_filtered_set() -> None:
    p = plan([node("py", ["python"])], filters={"exclude_title": ["intern"]})
    jobs = [job(1, "Python dev"), job(2, "Python intern"), job(3, "Cook", "python")]
    result = rank(jobs, p, now=NOW)
    assert result[0].score == round(2 * idf(2, 2), 4)


def test_r4_only_found_and_scored_states() -> None:
    p = plan([node("py", ["python"])])
    jobs = [
        job(i, "Python", state=s) for i, s in enumerate(["found", "scored", "applied", "closed"], 1)
    ]
    assert [r.job_id for r in rank(jobs, p, now=NOW)] == [1, 2]


def test_r5_matched_explains_best_phrase_per_node() -> None:
    p = plan(
        [
            node("role", ["engineer", "developer"]),
            node("lang", ["python", "go"]),
            node("x", ["cobol"]),
        ]
    )
    jobs = [job(1, "Developer", "python and go"), job(2, "Engineer", "go"), job(3, "Nurse")]
    result = {r.job_id: r for r in rank(jobs, p, now=NOW)}
    assert result[1].matched == {"role": "developer", "lang": "python"}
    assert result[2].matched == {"role": "engineer", "lang": "go"}
    assert 3 not in result  # nothing matched: zero score dropped


def test_r5_ties_sort_by_job_id_and_top_is_respected() -> None:
    p = plan([node("py", ["python"])])
    jobs = [job(i, "Python") for i in (9, 3, 7, 1, 5)]
    assert [r.job_id for r in rank(jobs, p, now=NOW)] == [1, 3, 5, 7, 9]
    assert [r.job_id for r in rank(jobs, p, now=NOW, top=2)] == [1, 3]
    assert rank(jobs, p, now=NOW, top=0) == []


def test_r5_scores_are_rounded_to_four_places() -> None:
    p = plan([node("py", ["python"], weight=3)])
    score = rank([job(1, "Python"), job(2, "Cook")], p, now=NOW)[0].score
    assert score == round(score, 4)
    assert score == round(3 * 2 * idf(2, 1), 4)


def test_extra_symbol_phrases_c_plus_plus_and_dot_net() -> None:
    p = plan([node("lang", ["c++", ".net"])])
    jobs = [
        job(1, "C++ developer"),
        job(2, "Engineer", "we use .NET daily"),
        job(3, "C developer", "we like c and c+ only"),
        job(4, "Engineer", "abc++def and x.network"),
    ]
    result = {r.job_id: r.matched for r in rank(jobs, p, now=NOW)}
    assert result == {1: {"lang": "c++"}, 2: {"lang": ".net"}}


def test_extra_word_boundaries_for_plain_words() -> None:
    p = plan([node("go", ["go"])])
    jobs = [job(1, "Go developer"), job(2, "Django developer", "category"), job(3, "x", "uses go.")]
    assert [r.job_id for r in rank(jobs, p, now=NOW)] == [1, 3]


def test_extra_missing_description_and_does_not_mutate_input() -> None:
    p = plan([node("py", ["python"])])
    jobs = [job(1, "Python", None), job(2, None, "python")]
    before = [dict(j) for j in jobs]
    assert [r.job_id for r in rank(jobs, p, now=NOW)] == [1, 2]
    assert jobs == before


def test_extra_empty_input() -> None:
    assert rank([], plan([node("py", ["python"])]), now=NOW) == []


# ---------- spec section 18.3: value rules ----------


def _value_run(jobs_list, value, stored=None, default="ignore"):
    from jobhunt.rank import apply_value

    p = plan([node("n", ["engineer"])], value=value)
    ranked = rank(jobs_list, p, now=NOW, top=50)
    return apply_value(
        ranked, {j["id"]: j for j in jobs_list}, stored or {}, p.value, sponsorship_default=default
    )


def test_v3_pay_below_minimum_is_dropped_and_counted() -> None:
    jobs_list = [
        job(1, "engineer", "Salary $60,000 - $70,000 per year"),
        job(2, "engineer", "Salary $150,000 - $170,000 per year"),
        job(3, "engineer", "no pay listed"),
    ]
    report = _value_run(jobs_list, {"min_pay": 100_000})
    assert {i.job_id for i in report.items} == {2, 3}
    assert report.dropped == {"pay below your minimum": 1}


def test_v3_higher_pay_ranks_higher_and_unknown_is_not_punished() -> None:
    jobs_list = [
        job(1, "engineer", "Salary $100,000 - $110,000 per year"),
        job(2, "engineer", "Salary $190,000 - $210,000 per year"),
        job(3, "engineer", "nothing"),
    ]
    report = _value_run(jobs_list, {"min_pay": 100_000, "target_pay": 200_000})
    by_id = {i.job_id: i for i in report.items}
    assert by_id[2].score > by_id[3].score
    assert by_id[3].score == by_id[3].base_score
    assert by_id[2].score <= by_id[2].base_score * 1.5 + 1e-6


def test_v3_sponsorship_modes() -> None:
    jobs_list = [
        job(1, "engineer", "We are unable to sponsor visas."),
        job(2, "engineer", "We do sponsor H-1B visas."),
        job(3, "engineer", "Remote."),
    ]
    assert {i.job_id for i in _value_run(jobs_list, {}).items} == {1, 2, 3}
    assert {i.job_id for i in _value_run(jobs_list, {}, default="exclude_no").items} == {2, 3}
    assert {i.job_id for i in _value_run(jobs_list, {"sponsorship": "only_yes"}).items} == {2}
    # an explicit plan value beats the default
    explicit = _value_run(jobs_list, {"sponsorship": "ignore"}, default="exclude_no")
    assert {i.job_id for i in explicit.items} == {1, 2, 3}
    preferred = _value_run(jobs_list, {"sponsorship": "prefer_yes"})
    assert preferred.items[0].job_id == 2


def test_v3_saved_facts_win_over_text() -> None:
    jobs_list = [job(1, "engineer", "We are unable to sponsor visas. Salary $50,000 - $60,000")]
    stored = {1: {"pay_low": 150_000, "pay_high": 160_000, "sponsorship": "yes"}}
    report = _value_run(jobs_list, {"min_pay": 100_000}, stored, default="exclude_no")
    assert [i.job_id for i in report.items] == [1]
    facts = report.items[0].facts
    assert (facts.pay_source, facts.sponsorship_source) == ("ai", "ai")


def test_v3_plan_value_validation() -> None:
    import pytest as _pytest

    from jobhunt.plan import PlanError

    bad = [
        {"min_pay": 5},
        {"min_pay": "100k"},
        {"target_pay": 150_000},
        {"min_pay": 150_000, "target_pay": 100_000},
        {"sponsorship": "maybe"},
        {"bonus": 1},
    ]
    for value in bad:
        with _pytest.raises(PlanError):
            plan([node("n", ["engineer"])], value=value)
    ok = plan([node("n", ["engineer"])], value={"min_pay": 100_000, "sponsorship": "exclude_no"})
    assert ok.value.min_pay == 100_000 and ok.value.sponsorship == "exclude_no"
