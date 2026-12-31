"""The routes and limits of the two build workflows."""

from pathlib import Path

import pytest
import yaml


ROOT = Path(__file__).resolve().parents[1]
if ROOT.name == "mutants":
    ROOT = ROOT.parent

CI_FIRST = "build.yaml"
REVIEW_FIRST = "build-review-first.yaml"
BOTH = [CI_FIRST, REVIEW_FIRST]


def workflow(name):
    path = ROOT / "workflows" / name
    assert path.is_file(), f"workflows/{name} is missing"
    return yaml.safe_load(path.read_text())["workflow"]


def steps(name):
    return {step["id"]: step for step in workflow(name)["steps"]}


def routes(name):
    """Every (step, exit, target) in the file."""
    # PyYAML reads the key `on` as the boolean True.
    return [
        (step["id"], exit, target)
        for step in workflow(name)["steps"]
        for exit, target in step["next_hop"].get(True, {}).items()
    ]


def walk(name, failed_reviews=0, red_runs=0):
    """The steps one run takes when that many reviews fail and CI runs are red."""
    to_fail = {"review": failed_reviews, "publish": red_runs}
    onward = {(source, exit): target for source, exit, target in routes(name)}
    entry = workflow(name)["entry"]["role"]
    current = next(s["id"] for s in workflow(name)["steps"] if s["actor_role"] == entry)
    taken = [current]
    while True:
        if to_fail.get(current):
            to_fail[current] -= 1
            exit = "failed"
        else:
            exit = "done" if (current, "done") in onward else "handoff"
        current = onward.get((current, exit))
        if current is None:
            return taken
        taken.append(current)
        assert len(taken) <= 60, f"the run does not end: {taken[:12]}"


@pytest.mark.parametrize(
    "name, order",
    [
        (CI_FIRST, ["build", "publish", "review", "release", "merge", "clean-up"]),
        (REVIEW_FIRST, ["build", "review", "publish", "merge", "clean-up"]),
    ],
)
def test_a_slice_with_no_failure_takes_these_steps(name, order):
    assert walk(name) == order


@pytest.mark.parametrize(
    "name, identity",
    [(CI_FIRST, ("build", 3)), (REVIEW_FIRST, ("build-review-first", 1))],
)
def test_each_file_has_its_own_id_and_version(name, identity):
    spec = workflow(name)

    assert (spec["id"], spec["version"]) == identity


@pytest.mark.parametrize("name", BOTH)
def test_every_route_leads_to_a_step_and_failures_go_back_to_build(name):
    assert [route for route in routes(name) if route[2] not in steps(name)] == []
    for step in ("review", "publish", "release"):
        if step in steps(name):
            assert (step, "failed", "build") in routes(name)


@pytest.mark.parametrize("name", BOTH)
def test_only_a_finished_merge_leads_to_clean_up(name):
    into = [(s, exit) for s, exit, target in routes(name) if target == "clean-up"]
    out_of_merge = [(exit, t) for source, exit, t in routes(name) if source == "merge"]

    assert into == [("merge", "done")]
    assert out_of_merge == [("done", "clean-up")]


@pytest.mark.parametrize("name", BOTH)
def test_clean_up_belongs_to_the_owner_and_ends_the_run(name):
    step = steps(name).get("clean-up")

    assert step is not None
    assert step["actor_role"] == "owner"
    assert sorted(step["allowed_exits"]) == ["done", "waiting"]
    assert step["next_hop"] == {"mode": "forbid"}
    assert "gate" not in step


@pytest.mark.parametrize("name", BOTH)
def test_the_merge_step_keeps_its_exits_and_gate(name):
    step = steps(name)["merge"]

    assert sorted(step["allowed_exits"]) == ["done", "failed", "waiting"]
    assert step["gate"]["target"] == "operator"
    assert step["gate"]["evidence_ref"] == "PROOF.md"


@pytest.mark.parametrize(
    "name, clean, per_failed_review, per_red_run",
    [(CI_FIRST, 5, 3, 2), (REVIEW_FIRST, 4, 2, 3)],
)
def test_the_loop_limit_leaves_room_for_fix_rounds(
    name, clean, per_failed_review, per_red_run
):
    limit = workflow(name)["loop_guards"]["max_hops"]
    mixes = [(reviews, red) for reviews in range(10) for red in range(10)]

    assert [
        (reviews, red)
        for reviews, red in mixes
        if len(walk(name, reviews, red)) - 1
        != clean + per_failed_review * reviews + per_red_run * red
    ] == [], "(failed reviews, red CI runs) whose hop count differs"
    assert limit == 21


def test_five_failed_reviews_fit_when_ci_runs_first():
    limit = workflow(CI_FIRST)["loop_guards"]["max_hops"]

    assert len(walk(CI_FIRST, failed_reviews=5)) - 1 <= limit


def shared(name):
    """What a change to one file must also change in the other."""
    spec = workflow(name)
    by_id = steps(name)
    build = dict(by_id["build"])
    # Only the step it hands to, and a release among the returns, may differ.
    del build["next_hop"]
    build["objective"] = " ".join(build["objective"].split()).replace(
        "review, CI or release,", "review or CI,"
    )
    return {
        "roles": spec["roles"],
        "exception routing": spec["exception_routing"],
        "turn rule": spec["coordination_terminal_turn_rule"],
        "build step": build,
        "merge step": by_id["merge"],
        "clean-up step": by_id["clean-up"],
        "loop limit": spec["loop_guards"],
    }


def test_the_two_files_agree_on_everything_but_the_order():
    assert shared(CI_FIRST) == shared(REVIEW_FIRST)
