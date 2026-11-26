from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import pytest

from jobhunt.plan import Demote, Filters, Node, Plan, PlanError, load_plan, parse_plan

VALID: dict[str, Any] = {
    "version": 1,
    "nodes": [
        {"id": "role", "weight": 3, "phrases": ["Software Engineer", "backend engineer"]},
        {"id": "python", "weight": 2.5, "phrases": ["python", "django", "fastapi"]},
    ],
    "demote": [{"phrase": "senior staff", "factor": 0.5}],
    "filters": {
        "locations": ["New York", "Remote"],
        "exclude_title": ["intern"],
        "max_age_days": 30,
    },
}


def variant(mutate: Any) -> dict[str, Any]:
    data = copy.deepcopy(VALID)
    mutate(data)
    return data


def test_r1_valid_plan_loads(tmp_path: Path) -> None:
    path = tmp_path / "plan.json"
    path.write_text(json.dumps(VALID))
    plan = load_plan(path)
    assert plan == parse_plan(VALID)
    assert plan == Plan(
        version=1,
        nodes=(
            Node("role", 3.0, ("software engineer", "backend engineer")),
            Node("python", 2.5, ("python", "django", "fastapi")),
        ),
        demote=(Demote("senior staff", 0.5),),
        filters=Filters(("new york", "remote"), ("intern",), 30),
    )


def test_r1_minimal_plan_and_dedupe() -> None:
    plan = parse_plan(
        {"version": 1, "nodes": [{"id": "a", "weight": 1, "phrases": ["X", " x ", "y"]}]}
    )
    assert plan.nodes[0].phrases == ("x", "y")
    assert plan.demote == ()
    assert plan.filters == Filters()


BAD = [
    ("plan: must be an object", []),
    ("version: missing", {"nodes": VALID["nodes"]}),
    ("version: must be the integer 1", variant(lambda d: d.update(version=2))),
    ("version: must be the integer 1", variant(lambda d: d.update(version=True))),
    ("plan: unknown key(s) extra", variant(lambda d: d.update(extra=1))),
    ("nodes: missing", {"version": 1}),
    ("nodes: must be a list", variant(lambda d: d.update(nodes={}))),
    ("nodes: must have 1 to 30", variant(lambda d: d.update(nodes=[]))),
    (
        "nodes: must have 1 to 30",
        variant(
            lambda d: d.update(
                nodes=[{"id": f"n{i}", "weight": 1, "phrases": ["a"]} for i in range(31)]
            )
        ),
    ),
    ("nodes[1]: must be an object", variant(lambda d: d["nodes"].__setitem__(1, "x"))),
    ("nodes[1]: unknown key(s) color", variant(lambda d: d["nodes"][1].update(color="red"))),
    ("nodes[1].id: missing", variant(lambda d: d["nodes"][1].pop("id"))),
    ("nodes[1].id", variant(lambda d: d["nodes"][1].update(id="Has Space"))),
    ("nodes[1].id", variant(lambda d: d["nodes"][1].update(id="a" * 41))),
    ("nodes[1].id", variant(lambda d: d["nodes"][1].update(id=5))),
    ("nodes[1].id: duplicate", variant(lambda d: d["nodes"][1].update(id="role"))),
    ("nodes[1].weight", variant(lambda d: d["nodes"][1].update(weight=0))),
    ("nodes[1].weight", variant(lambda d: d["nodes"][1].update(weight=10.5))),
    ("nodes[1].weight", variant(lambda d: d["nodes"][1].update(weight=True))),
    ("nodes[1].weight", variant(lambda d: d["nodes"][1].update(weight="3"))),
    ("nodes[1].weight", variant(lambda d: d["nodes"][1].update(weight=float("nan")))),
    ("nodes[1].phrases: must have 1 to 30", variant(lambda d: d["nodes"][1].update(phrases=[]))),
    (
        "nodes[1].phrases: must have 1 to 30",
        variant(lambda d: d["nodes"][1].update(phrases=[f"p{i}" for i in range(31)])),
    ),
    ("nodes[1].phrases: must be a list", variant(lambda d: d["nodes"][1].update(phrases="python"))),
    (
        "nodes[1].phrases[1]: must be a string",
        variant(lambda d: d["nodes"][1]["phrases"].__setitem__(1, 7)),
    ),
    (
        "nodes[1].phrases[0]: must be 1 to 80",
        variant(lambda d: d["nodes"][1]["phrases"].__setitem__(0, "  ")),
    ),
    (
        "nodes[0].phrases[0]: must be 1 to 80",
        variant(lambda d: d["nodes"][0]["phrases"].__setitem__(0, "a" * 81)),
    ),
    ("demote: must be a list", variant(lambda d: d.update(demote={}))),
    ("demote[0]: unknown key(s) why", variant(lambda d: d["demote"][0].update(why="x"))),
    ("demote[0].phrase: missing", variant(lambda d: d["demote"][0].pop("phrase"))),
    ("demote[0].phrase: must be a string", variant(lambda d: d["demote"][0].update(phrase=None))),
    ("demote[0].factor", variant(lambda d: d["demote"][0].update(factor=1))),
    ("demote[0].factor", variant(lambda d: d["demote"][0].update(factor=0))),
    ("demote[0].factor", variant(lambda d: d["demote"][0].update(factor=True))),
    ("filters: must be an object", variant(lambda d: d.update(filters=[]))),
    ("filters: unknown key(s) salary", variant(lambda d: d["filters"].update(salary=1))),
    ("filters.locations: must be a list", variant(lambda d: d["filters"].update(locations="NYC"))),
    (
        "filters.locations[0]: must be a string",
        variant(lambda d: d["filters"].update(locations=[1])),
    ),
    (
        "filters.exclude_title[1]: must be 1 to 80",
        variant(lambda d: d["filters"].update(exclude_title=["a", ""])),
    ),
    ("filters.max_age_days", variant(lambda d: d["filters"].update(max_age_days=0))),
    ("filters.max_age_days", variant(lambda d: d["filters"].update(max_age_days=366))),
    ("filters.max_age_days", variant(lambda d: d["filters"].update(max_age_days=True))),
    ("filters.max_age_days", variant(lambda d: d["filters"].update(max_age_days=7.5))),
    ("filters.max_age_days", variant(lambda d: d["filters"].update(max_age_days=None))),
]


@pytest.mark.parametrize(("message", "data"), BAD, ids=[m for m, _ in BAD])
def test_r1_bad_plan_names_the_path(message: str, data: Any) -> None:
    with pytest.raises(PlanError) as info:
        parse_plan(data)
    assert message in str(info.value)


def test_extra_load_plan_errors(tmp_path: Path) -> None:
    with pytest.raises(PlanError, match="cannot read"):
        load_plan(tmp_path / "missing.json")
    bad = tmp_path / "plan.json"
    bad.write_text("{not json")
    with pytest.raises(PlanError, match="not valid JSON"):
        load_plan(bad)


def test_extra_plan_is_frozen() -> None:
    plan = parse_plan(VALID)
    with pytest.raises(AttributeError):
        plan.version = 2  # type: ignore[misc]
